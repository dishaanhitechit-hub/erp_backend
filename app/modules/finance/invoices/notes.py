"""
Debit note (purchase invoice) and credit note (sale invoice): one set of rules.

  * made on ONE approved tax invoice, of its own party and not before its date;
  * total ≤ what is still open on the invoice, and the basic of all its notes ≤ the basic of the
    invoice — so nothing that was paid, noted or journalled is used twice;
  * the GST % is typed by the user, and so is the type: IGST, or CGST + SGST in halves, never both.
    Both start as on the invoice; the form warns when they differ, the save allows it;
  * on the payment and receipt screens the whole value of a note, GST included, comes off the basic of
    the invoice first (balance.settle_notes). In the ledger its GST is on the GST account;
  * the reason decides the account (reasons.py): a CC of the invoice, and for a recovery also another
    Profit & Loss CC; what the customer supplied goes to a cost CC only; never more on a CC than the invoice has on it. TDS, retention, advances … are
    refused, they belong in a journal. Accounts:
        Debit note   Dr vendor   Cr CC (the cost goes down)   Cr GST input
        Credit note  Dr CC (the sale goes down)   Dr GST output   Cr client
"""
from decimal import Decimal, InvalidOperation

from sqlalchemy.orm import joinedload

from app.extensions import db
from app.models.cc_code import CCCode
from app.models.creditNote import CreditNoteGst, CreditNoteItem
from app.models.debitNote import DebitNoteGst, DebitNoteItem
from app.modules.finance.gst_amounts import note_gst
from app.utils.date_utils import parse_entry_date, today_ist
from .balance import NOTE, figures, lock_invoice
from .journal_link import ZERO, d2
from .reasons import ANY_PL, COST, NOT_A_NOTE, RULES, misfit
from .service import GST_TYPES, accounts_of, gst_of, nature_of

CHILDREN = {"purchase": (DebitNoteItem, DebitNoteGst, "debit_note_id", "purchase_bill_id"),
            "sale": (CreditNoteItem, CreditNoteGst, "credit_note_id", "sale_bill_id")}
WORD = {"purchase": "debit note", "sale": "credit note"}
MODES = {"IGST": ("IGST",), "CGST_SGST": ("CGST", "SGST")}
MAX_GST = Decimal("40")           # the highest GST rate there is: 180 or 81 is a slip of the finger


def _number(value, what):
    try:
        v = Decimal(str(value or 0))
        if not v.is_finite() or v < 0:
            raise InvalidOperation
        return v
    except InvalidOperation:
        raise ValueError(f"{what} is not a valid amount")


def _in_profit_and_loss(cc):
    return bool(cc.pl_linked) or bool(cc.group and cc.group.head_under == "Profit & Loss")


def is_cost(cc):
    """An expense account of the Profit & Loss (the same test as the P&L report)."""
    from app.modules.finance.accounting.ledger_service import _pl_is_income
    return _in_profit_and_loss(cc) and not _pl_is_income(cc.pl_group if cc.pl_linked and cc.pl_group else cc.group)


def _rate(value):
    return f"{value.normalize():f}%"


def _read_items(kind, rows, bill, note_id):
    """Checked lines: [{ccCode, ccName, reasonCode, reason, description, basicAmount, gstPercent}]"""
    wanted = {str(r.get("ccCode") or "").strip().upper() for r in rows}
    ccs = {c.cc_code.upper(): c for c in CCCode.query.options(joinedload(CCCode.group))
           .filter(db.func.upper(CCCode.cc_code).in_(wanted))}
    own = accounts_of(kind, bill, note_id)
    nature = nature_of(kind, bill)
    on_cc = {}
    out = []
    for n, r in enumerate(rows, start=1):
        if r.get("reasonCode") in NOT_A_NOTE[kind]:
            reason, instead = NOT_A_NOTE[kind][r["reasonCode"]]
            raise ValueError(f"Line {n}: {reason} is not a {WORD[kind]}. {instead}")
        if r.get("reasonCode") not in RULES[kind]:
            raise ValueError(f"Line {n}: select the reason")
        reason, account, _ = RULES[kind][r["reasonCode"]]
        only = misfit(r["reasonCode"], nature)
        if only:
            raise ValueError(f"Line {n}: {reason} is only for a {only} invoice, this is a {nature} invoice. "
                             "Select another reason or the right invoice")
        cc = ccs.get(str(r.get("ccCode") or "").strip().upper())
        if not cc:
            raise ValueError(f"Line {n}: select the CC code the amount goes back to")
        mine = own.get(cc.cc_code.upper())
        if cc.gst_account_type or (not mine and (cc.status != "Active" or cc.is_system)):
            raise ValueError(f"Line {n}: CC code {cc.cc_code} can't be used on a {WORD[kind]}")
        if account == COST and not is_cost(cc):
            raise ValueError(f"Line {n}: {reason} is our cost, the sale does not change. Select a cost CC, not {cc.cc_code}")
        if not mine and own and account not in (ANY_PL, COST):
            raise ValueError(f"Line {n}: {reason} goes back to the CC of the invoice ({', '.join(c['ccCode'] for c in own.values())}), "
                             f"not to {cc.cc_code}")
        if not mine and not _in_profit_and_loss(cc):
            raise ValueError(f"Line {n}: {cc.cc_code} is a Balance Sheet account. Use a CC of the invoice or a Profit & Loss CC")
        basic, pct = d2(_number(r.get("basicAmount"), f"Line {n}: basic")), d2(_number(r.get("gstPercent"), f"Line {n}: GST %"))
        if basic <= 0:
            raise ValueError(f"Line {n}: enter the basic amount")
        if pct > MAX_GST:
            raise ValueError(f"Line {n}: GST {_rate(pct)} is not a GST rate, the highest is {_rate(MAX_GST)}")
        if mine and len(own) > 1:                     # one CC: the limit of the whole invoice says it better
            on_cc[cc.cc_code] = on_cc.get(cc.cc_code, ZERO) + basic
            if on_cc[cc.cc_code] > mine["remainingBasic"]:
                raise ValueError(f"Line {n}: only {mine['remainingBasic']:,.2f} is left on {cc.cc_code} of this invoice")
        out.append({"ccCode": cc.cc_code, "ccName": cc.cc_name, "reasonCode": r["reasonCode"], "reason": reason,
                    "description": r.get("description"), "basicAmount": basic, "gstPercent": pct})
    return out


def _check_limits(kind, bill, party_id, entry_date, basic, total, note_id):
    f = figures(kind, [bill], exclude_note=note_id)[bill.id]
    no, word = f["invoiceNo"], WORD[kind]
    if not f["partyId"] or (party_id and int(party_id) != f["partyId"]):
        raise ValueError(f"Invoice {no} is of {f['partyName'] or 'no party'}, not of the selected party")
    if entry_date < f["_date"]:
        raise ValueError(f"The {word} date is before invoice {no} ({f['_date']:%d-%m-%Y})")
    left = max(d2(bill.basic_amount) - f["_note_basic"], ZERO)
    if basic > left:
        raise ValueError(f"Basic {basic:,.2f} is more than the {left:,.2f} basic left on invoice {no}"
                         + (f" ({f['_note_basic']:,.2f} is on other {word}s)" if f["_note_basic"] else ""))
    # the round off of the invoice itself may be on top
    if total > max(f["_open"], ZERO) + abs(d2(bill.round_off)):
        raise ValueError(f"Total {total:,.2f} is more than the {max(f['_open'], ZERO):,.2f} remaining on invoice {no}. "
                         "What is paid, received, or on other notes and journals can't be used again")
    return f


def _types(bill, mode, with_gst):
    """GST rows of a note: the user's choice, else as on the invoice."""
    if mode and mode not in MODES:
        raise ValueError("GST is either IGST, or CGST + SGST")
    types = MODES[mode] if mode else tuple(gst_of(bill)[0])
    if with_gst and not types:
        raise ValueError("Select the GST type: IGST, or CGST + SGST")
    return types


def fill_note(kind, note, data):
    """Put the posted form on a new or Draft / Reback note (flushes). ValueError says what is wrong."""
    Item, Gst, fk, link = CHILDREN[kind]
    invoice_id = data.get("purchaseBillId" if kind == "purchase" else "saleBillId")
    if not invoice_id:
        raise ValueError(f"Select the {'purchase' if kind == 'purchase' else 'sale'} invoice: a {WORD[kind]} is made on an invoice")
    if not data.get("items"):
        raise ValueError("At least one item required")
    bill = lock_invoice(kind, invoice_id, note.project_code)
    items = _read_items(kind, data["items"], bill, note.id)
    entry_date = parse_entry_date(data.get("entryDate"), "Date") or note.entry_date or today_ist()

    basic = sum((i["basicAmount"] for i in items), ZERO)
    with_gst = any(i["gstPercent"] for i in items)
    types = _types(bill, data.get("gstMode"), with_gst)
    rows = [{"gstType": t, "isSelected": with_gst and t in types} for t in GST_TYPES]
    amounts = [d2(a) for a in note_gst(basic, rows, items)] if with_gst else [ZERO] * len(rows)
    gst = sum(amounts, ZERO)
    # lines are rounded one by one, the invoice as a whole: a note on all that is left takes its exact GST
    used = figures(kind, [bill], exclude_note=note.id)[bill.id]
    spare = d2(bill.gst_amount) - used["_note_gst"]
    full = basic == d2(bill.basic_amount) - used["_note_basic"]
    near = max(Decimal("0.05"), basic * Decimal("0.00005"))           # a rate has two decimals only
    if set(types) == set(gst_of(bill)[0]) and gst > 0 and spare > 0 and abs(gst - spare) <= near and (full or gst > spare):
        last = max(n for n, a in enumerate(amounts) if a)
        amounts[last] -= gst - spare
        gst = spare
    f = _check_limits(kind, bill, data.get("vendorId"), entry_date, basic, basic + gst, note.id)

    note.entry_date, note.vendor_id = entry_date, f["partyId"]
    setattr(note, link, bill.id)
    note.basic_amount, note.gst_amount, note.total_amount = basic, gst, basic + gst
    if data.get("remarks") is not None:
        note.remarks = data["remarks"]
    db.session.add(note)
    db.session.flush()

    for Model in (Item, Gst):
        Model.query.filter_by(**{fk: note.id}).delete()
    for n, i in enumerate(items, start=1):
        db.session.add(Item(**{fk: note.id}, sl_no=n, cc_code=i["ccCode"], cc_name=i["ccName"],
                            reason_code=i["reasonCode"], reason=i["reason"], description=i["description"],
                            basic_amount=i["basicAmount"], gst_percent=i["gstPercent"],
                            total_amount=i["basicAmount"] + d2(i["basicAmount"] * i["gstPercent"] / 100)))
    from app.modules.finance.accounting.posting_rules import _resolve_gst_cc
    side = "Input" if kind == "purchase" else "Output"
    for row, amount in zip(rows, amounts):
        code = _resolve_gst_cc(side, row["gstType"])
        if row["isSelected"] and not code:                       # found here, not when it is approved
            raise ValueError(f"There is no {side} {row['gstType']} account in CC Code master")
        code = code or row["gstType"]
        db.session.add(Gst(**{fk: note.id}, gst_type=row["gstType"], cc_code=code, cc_name=f"{side}-{row['gstType']}",
                           percent=d2(amount * 100 / basic) if basic else ZERO, gst_amount=amount,
                           is_selected=row["isSelected"]))
    db.session.flush()
    db.session.expire(note, ["items", "gst_lines"])


def check_note(kind, note):
    """Once more when the note is submitted and approved: the invoice may have been sent back, paid …"""
    invoice_id = getattr(note, CHILDREN[kind][3])
    if not invoice_id:
        raise ValueError(f"This {WORD[kind]} has no invoice. Edit it and select the invoice")
    bill = lock_invoice(kind, invoice_id, note.project_code)
    _read_items(kind, [{"ccCode": i.cc_code, "reasonCode": i.reason_code, "basicAmount": i.basic_amount,
                        "gstPercent": i.gst_percent} for i in note.items], bill, note.id)
    _check_limits(kind, bill, note.vendor_id, note.entry_date, d2(note.basic_amount), d2(note.total_amount), note.id)


def item_payload(i):
    return {"id": i.id, "slNo": i.sl_no, "ccCode": i.cc_code, "ccName": i.cc_name,
            "reasonCode": i.reason_code, "reason": i.reason, "description": i.description,
            "basicAmount": float(i.basic_amount or 0), "gstPercent": float(i.gst_percent or 0),
            "totalAmount": float(i.total_amount or 0)}


def invoice_payload(kind, note):
    """The invoice part of a note: what the form, the list and the print show."""
    from app.utils.date_utils import fmt_date
    from .balance import get_invoice, invoice_date, invoice_no
    from .service import orders_of
    invoice_id = getattr(note, CHILDREN[kind][3])
    bill = get_invoice(kind, invoice_id) if invoice_id else None
    orders = orders_of(kind, bill) if bill else []
    return {
        "invoiceId": invoice_id,
        "invoiceNo": invoice_no(kind, bill) if bill else None,
        "invoiceDate": fmt_date(invoice_date(kind, bill)) if bill else None,
        "partyInvoiceNo": bill.vendor_bill_no if bill and kind == "purchase" else None,
        "partyInvoiceDate": fmt_date(bill.vendor_bill_date) if bill and kind == "purchase" else None,
        "invoiceAmount": float(bill.total_invoice_amount or 0) if bill else None,
        "orderKey": orders[0]["key"] if orders else None,
        "orderNumber": ", ".join(o["orderNo"] or "" for o in orders) or None,
        "orderErpNo": ", ".join(o["erpNo"] for o in orders if o["erpNo"]) or None,
        "orderDate": orders[0]["orderDate"] if orders else None,
        "orderType": orders[0]["orderType"] if orders else None,
    }


__all__ = ["NOTE", "check_note", "fill_note", "invoice_payload", "item_payload"]

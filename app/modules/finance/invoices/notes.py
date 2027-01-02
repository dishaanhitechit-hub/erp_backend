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


def _number(value, n, field, what):
    try:
        v = Decimal(str(value or 0))
        if not v.is_finite() or v < 0:
            raise InvalidOperation
        return v
    except InvalidOperation:
        raise LineError(n, field, f"{what} is not a valid amount")


def _in_profit_and_loss(cc):
    return bool(cc.pl_linked) or bool(cc.group and cc.group.head_under == "Profit & Loss")


def is_cost(cc):
    """An expense account of the Profit & Loss (the same test as the P&L report)."""
    from app.modules.finance.accounting.ledger_service import _pl_is_income
    return _in_profit_and_loss(cc) and not _pl_is_income(cc.pl_group if cc.pl_linked and cc.pl_group else cc.group)


def _rate(value):
    return f"{value.normalize():f}%"


class LineError(ValueError):
    """What is wrong with one line, and in which column (the upload marks that cell)."""

    def __init__(self, n, field, text):
        super().__init__(f"Line {n}: {text}")
        self.field, self.text = field, text


def load_ccs(codes):
    """{CODE: CC} of the codes on the lines, in one query."""
    wanted = {str(c or "").strip().upper() for c in codes} - {""}
    if not wanted:
        return {}
    return {c.cc_code.upper(): c for c in CCCode.query.options(joinedload(CCCode.group), joinedload(CCCode.pl_group))
            .filter(db.func.upper(CCCode.cc_code).in_(wanted))}


def read_line(kind, n, r, own, ccs, nature, on_cc):
    """Line n, checked: {ccCode, ccName, reasonCode, reason, description, basicAmount, gstPercent}.
    own: accounts_of the invoice; on_cc: {CC: basic of the lines before}, kept up to date here."""
    if r.get("reasonCode") in NOT_A_NOTE[kind]:
        reason, instead = NOT_A_NOTE[kind][r["reasonCode"]]
        raise LineError(n, "reason", f"{reason} is not a {WORD[kind]}. {instead}")
    if r.get("reasonCode") not in RULES[kind]:
        raise LineError(n, "reason", "select the reason")
    reason, account, _ = RULES[kind][r["reasonCode"]]
    only = misfit(r["reasonCode"], nature)
    if only:
        raise LineError(n, "reason", f"{reason} is only for a {only} invoice, this is a {nature} invoice. "
                                     "Select another reason or the right invoice")
    cc = ccs.get(str(r.get("ccCode") or "").strip().upper())
    if not cc:
        raise LineError(n, "ccCode", "select the CC code the amount goes back to")
    mine = own.get(cc.cc_code.upper())
    if cc.gst_account_type or (not mine and (cc.status != "Active" or cc.is_system)):
        raise LineError(n, "ccCode", f"CC code {cc.cc_code} can't be used on a {WORD[kind]}")
    if account == COST and not is_cost(cc):
        raise LineError(n, "ccCode", f"{reason} is our cost, the sale does not change. Select a cost CC, not {cc.cc_code}")
    if not mine and own and account not in (ANY_PL, COST):
        raise LineError(n, "ccCode", f"{reason} goes back to the CC of the invoice ({', '.join(c['ccCode'] for c in own.values())}), "
                                     f"not to {cc.cc_code}")
    if not mine and not _in_profit_and_loss(cc):
        raise LineError(n, "ccCode", f"{cc.cc_code} is a Balance Sheet account. Use a CC of the invoice or a Profit & Loss CC")
    basic, pct = (d2(_number(r.get(k), n, k, what)) for k, what in (("basicAmount", "basic"), ("gstPercent", "GST %")))
    if basic <= 0:
        raise LineError(n, "basicAmount", "enter the basic amount")
    if pct > MAX_GST:
        raise LineError(n, "gstPercent", f"GST {_rate(pct)} is not a GST rate, the highest is {_rate(MAX_GST)}")
    if mine and len(own) > 1:                     # one CC: the limit of the whole invoice says it better
        on_cc[cc.cc_code] = on_cc.get(cc.cc_code, ZERO) + basic
        if on_cc[cc.cc_code] > mine["remainingBasic"]:
            raise LineError(n, "basicAmount", f"only {mine['remainingBasic']:,.2f} is left on {cc.cc_code} of this invoice")
    return {"ccCode": cc.cc_code, "ccName": cc.cc_name, "reasonCode": r["reasonCode"], "reason": reason,
            "description": r.get("description"), "basicAmount": basic, "gstPercent": pct}


def _check_limits(kind, bill, f, party_id, entry_date, basic, total):
    """f: figures of the invoice without this note."""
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


def _types(bill, mode, with_gst):
    """GST rows of a note: the user's choice, else as on the invoice."""
    if mode and mode not in MODES:
        raise ValueError("GST is either IGST, or CGST + SGST")
    types = MODES[mode] if mode else tuple(gst_of(bill)[0])
    if with_gst and not types:
        raise ValueError("Select the GST type: IGST, or CGST + SGST")
    return types


def _gst_account(kind, gst_type):
    from app.modules.finance.accounting.posting_rules import _resolve_gst_cc
    return _resolve_gst_cc("Input" if kind == "purchase" else "Output", gst_type)


def plan_note(kind, bill, f, items, entry_date, mode=None, party_id=None, gst_account=_gst_account):
    """
    Amounts and GST rows of a note with these checked lines, against figures `f` of its invoice (without
    this note). Reads and writes nothing else, so an upload can plan many notes one after the other.
    """
    basic = sum((i["basicAmount"] for i in items), ZERO)
    with_gst = any(i["gstPercent"] for i in items)
    types = _types(bill, mode, with_gst)
    rows = [{"gstType": t, "isSelected": with_gst and t in types} for t in GST_TYPES]
    amounts = [d2(a) for a in note_gst(basic, rows, items)] if with_gst else [ZERO] * len(rows)
    gst = sum(amounts, ZERO)
    # lines are rounded one by one, the invoice as a whole: a note on all that is left takes its exact GST
    spare = d2(bill.gst_amount) - f["_note_gst"]
    full = basic == d2(bill.basic_amount) - f["_note_basic"]
    near = max(Decimal("0.05"), basic * Decimal("0.00005"))           # a rate has two decimals only
    if set(types) == set(gst_of(bill)[0]) and gst > 0 and spare > 0 and abs(gst - spare) <= near and (full or gst > spare):
        last = max(n for n, a in enumerate(amounts) if a)
        amounts[last] -= gst - spare
        gst = spare
    _check_limits(kind, bill, f, party_id, entry_date, basic, basic + gst)
    side = "Input" if kind == "purchase" else "Output"
    for row, amount in zip(rows, amounts):
        row["amount"], row["ccCode"] = amount, gst_account(kind, row["gstType"])
        if row["isSelected"] and not row["ccCode"]:              # found here, not when it is approved
            raise ValueError(f"There is no {side} {row['gstType']} account in CC Code master")
    return {"billId": bill.id, "partyId": f["partyId"], "entryDate": entry_date, "items": items, "gstRows": rows,
            "basic": basic, "gst": gst, "total": basic + gst}


def put_plan(kind, note, plan):
    """The plan on the note's own columns; gives its new (lines, GST rows)."""
    Item, Gst, _, link = CHILDREN[kind]
    note.entry_date, note.vendor_id = plan["entryDate"], plan["partyId"]
    setattr(note, link, plan["billId"])
    basic = plan["basic"]
    note.basic_amount, note.gst_amount, note.total_amount = basic, plan["gst"], plan["total"]
    side = "Input" if kind == "purchase" else "Output"
    return ([Item(sl_no=n, cc_code=i["ccCode"], cc_name=i["ccName"], reason_code=i["reasonCode"], reason=i["reason"],
                  description=i["description"], basic_amount=i["basicAmount"], gst_percent=i["gstPercent"],
                  total_amount=i["basicAmount"] + d2(i["basicAmount"] * i["gstPercent"] / 100))
             for n, i in enumerate(plan["items"], start=1)],
            [Gst(gst_type=g["gstType"], cc_code=g["ccCode"] or g["gstType"], cc_name=f"{side}-{g['gstType']}",
                 percent=d2(g["amount"] * 100 / basic) if basic else ZERO, gst_amount=g["amount"], is_selected=g["isSelected"])
             for g in plan["gstRows"]])


def fill_note(kind, note, data):
    """Put the posted form on a new or Draft / Reback note (flushes). ValueError says what is wrong."""
    Item, Gst, fk, _ = CHILDREN[kind]
    invoice_id = data.get("purchaseBillId" if kind == "purchase" else "saleBillId")
    if not invoice_id:
        raise ValueError(f"Select the {'purchase' if kind == 'purchase' else 'sale'} invoice: a {WORD[kind]} is made on an invoice")
    if not data.get("items"):
        raise ValueError("At least one item required")
    bill = lock_invoice(kind, invoice_id, note.project_code)
    own, ccs, nature, on_cc = accounts_of(kind, bill, note.id), load_ccs(r.get("ccCode") for r in data["items"]), nature_of(kind, bill), {}
    items = [read_line(kind, n, r, own, ccs, nature, on_cc) for n, r in enumerate(data["items"], start=1)]
    plan = plan_note(kind, bill, figures(kind, [bill], exclude_note=note.id)[bill.id], items,
                     parse_entry_date(data.get("entryDate"), "Date") or note.entry_date or today_ist(),
                     data.get("gstMode"), data.get("vendorId"))
    lines, gst_rows = put_plan(kind, note, plan)
    if data.get("remarks") is not None:
        note.remarks = data["remarks"]
    db.session.add(note)
    db.session.flush()

    for Model in (Item, Gst):
        Model.query.filter_by(**{fk: note.id}).delete()
    for row in lines + gst_rows:
        setattr(row, fk, note.id)
        db.session.add(row)
    db.session.flush()
    db.session.expire(note, ["items", "gst_lines"])


def check_note(kind, note):
    """Once more when the note is submitted and approved: the invoice may have been sent back, paid …"""
    invoice_id = getattr(note, CHILDREN[kind][3])
    if not invoice_id:
        raise ValueError(f"This {WORD[kind]} has no invoice. Edit it and select the invoice")
    bill = lock_invoice(kind, invoice_id, note.project_code)
    own, ccs, nature, on_cc = accounts_of(kind, bill, note.id), load_ccs(i.cc_code for i in note.items), nature_of(kind, bill), {}
    for n, i in enumerate(note.items, start=1):
        read_line(kind, n, {"ccCode": i.cc_code, "reasonCode": i.reason_code, "basicAmount": i.basic_amount,
                            "gstPercent": i.gst_percent}, own, ccs, nature, on_cc)
    _check_limits(kind, bill, figures(kind, [bill], exclude_note=note.id)[bill.id], note.vendor_id, note.entry_date,
                  d2(note.basic_amount), d2(note.total_amount))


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

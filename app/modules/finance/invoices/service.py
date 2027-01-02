"""
Picking an invoice on a debit note, credit note or journal: party → order → invoice, each with what is
still open on it. Figures and limits: balance.py.
"""

from app.modules.billing.constants import SRN_CATEGORIES
from app.response import res
from app.utils.date_utils import fmt_date
from .balance import (
    NOTE, active_invoices, figures, get_invoice, held_by_cc, invoice_date, party_of, public,
)
from .journal_link import DEAD, KIND, REF, ZERO, d2, journal_effect
from .reasons import COST, MATERIAL, SERVICE, reason_rows

GST_TYPES = ("IGST", "CGST", "SGST")


def kind_of(value):
    """'purchase' | 'sale' (also the journal's 'purchase_bill' | 'sale_bill')."""
    kind = KIND.get(value, value)
    if kind not in REF:
        raise ValueError("type must be purchase or sale")
    return kind


def orders_of(kind, bill):
    """Orders an invoice belongs to: a purchase invoice has one, a sale invoice can bill several."""
    if kind == "purchase":
        brr = bill.brr
        for letter, name, order in (("M", "Material", brr.order if brr else None),
                                    ("S", "Service", brr.pw_order if brr else None)):
            if order:
                return [{"key": f"{letter}{order.id}", "orderNo": order.order_no, "erpNo": None, "orderType": name,
                         "orderDate": fmt_date(order.order_date), "title": order.category_code or ""}]
        return []
    orders = {o.id: o for o in [bill.og_so, *(s.og_so for s in bill.sources)] if o}
    return [{"key": f"O{o.id}", "orderNo": o.order_no or o.erp_no, "erpNo": o.erp_no, "orderType": "Sale",
             "orderDate": fmt_date(o.og_sale_order_date), "title": o.order_title or ""} for o in orders.values()]


# an order with one of these categories buys work, whichever order module it was made in
SERVICE_ORDERS = SRN_CATEGORIES | {"Service_Order"}


def nature_of(kind, bill):
    """
    'material' | 'service' | None (not known, or both on one invoice).
    Purchase: what the order buys. Sale, or a purchase without order: the HSN / SAC of every line
    (SAC = service, starts with 99).
    """
    if kind == "purchase" and bill.brr:
        if bill.brr.pw_order_id or (bill.brr.order_type or "").upper() == "SRN":
            return SERVICE
        if bill.brr.order:
            return SERVICE if (bill.brr.order.category_code or "").replace(" ", "_") in SERVICE_ORDERS else MATERIAL
    codes = [(i.hsn_sac or "").strip() for i in bill.items]
    if not codes or not all(c[:2].isdigit() for c in codes):
        return None
    natures = {SERVICE if c.startswith("99") else MATERIAL for c in codes}
    return natures.pop() if len(natures) == 1 else None


def _brief(kind, bill, f):
    purchase = kind == "purchase"
    return {
        **public(f),
        "invoiceType": REF[kind],
        "invoiceDate": fmt_date(invoice_date(kind, bill)),
        # the number and date on the vendor's own paper; our sale invoice has only one number
        "partyInvoiceNo": (bill.vendor_bill_no or "") if purchase else "",
        "partyInvoiceDate": fmt_date(bill.vendor_bill_date) if purchase else None,
        "basicAmount": float(bill.basic_amount or 0), "gstAmount": float(bill.gst_amount or 0),
        "orders": orders_of(kind, bill),
    }


def invoice_list(data):
    """
    ?type&projectCode[&partyId&orderKey&giveBack&excludeNoteId&excludeJournalId] — approved tax invoices
    with what remains on each. One used up by approved documents is finished and left out; one used up
    only because of documents not approved yet stays (lockedAmount). giveBack=1 (journal) also keeps
    the ones a hold can be given back on. exclude…: the document being edited does not lock its own.
    """
    try:
        kind, project = kind_of(data.get("type")), (data.get("projectCode") or "").strip()
        if not project:
            return res("projectCode required", [], 400)
        bills = active_invoices(kind, project, data.get("partyId"))
        f = figures(kind, bills, int(data.get("excludeNoteId") or 0), int(data.get("excludeJournalId") or 0))
        bills = [b for b in bills if f[b.id]["remainingAmount"] > 0 or f[b.id]["lockedAmount"] > 0
                 or (data.get("giveBack") and f[b.id]["heldAmount"] > 0)]
        rows = [_brief(kind, b, f[b.id]) for b in bills]
        if data.get("orderKey"):
            rows = [r for r in rows if any(o["key"] == data["orderKey"] for o in r["orders"])]
        return res("Invoices fetched", rows, 200)
    except ValueError as e:
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


def order_list(data):
    """?type&projectCode[&partyId&excludeNoteId] — orders with an invoice that invoice_list gives."""
    answer, code = invoice_list({k: data.get(k) for k in ("type", "projectCode", "partyId", "excludeNoteId")})
    if code != 200:
        return answer, code
    out = {}
    for r in answer["data"]:
        for o in r["orders"]:
            row = out.setdefault(o["key"], {**o, "partyId": r["partyId"], "partyName": r["partyName"],
                                            "partyGstin": r["partyGstin"], "invoiceCount": 0, "remainingAmount": 0.0, "lockedAmount": 0.0})
            row["invoiceCount"] += 1
            for k in ("remainingAmount", "lockedAmount"):
                row[k] = round(row[k] + r[k], 2)
    return res("Orders fetched", list(out.values()), 200)


def gst_of(bill):
    """([GST types charged], GST % of the whole invoice)"""
    types = [t for t in GST_TYPES if any(g.gst_type == t and g.is_selected and d2(g.gst_amount) > 0 for g in bill.gst_lines)]
    percent = sum((d2(g.percent) for g in bill.gst_lines if g.is_selected and g.gst_type in types), ZERO)
    if types and percent <= 0 and d2(bill.basic_amount) > 0:
        percent = d2(d2(bill.gst_amount) * 100 / d2(bill.basic_amount))
    return types, percent


def used_on_ccs(kind, bill_ids, exclude_note=None):
    """{invoice id: {CC code: basic its notes already took}} of many invoices in one query."""
    from sqlalchemy import func
    from app.extensions import db
    N, fk = NOTE[kind]
    Item = N.items.property.mapper.class_
    q = (db.session.query(fk, func.upper(Item.cc_code), func.sum(Item.basic_amount)).select_from(N).join(N.items)
         .filter(fk.in_(list(bill_ids)), N.workflow_status.notin_(DEAD)))
    if exclude_note:
        q = q.filter(N.id != exclude_note)
    out = {}
    for i, code, amount in q.group_by(fk, func.upper(Item.cc_code)):
        out.setdefault(i, {})[code] = d2(amount)
    return out


def accounts_of(kind, bill, exclude_note=None, used=None):
    """
    {CC code: {ccCode, ccName, basicAmount, remainingBasic, gstRates}} of an invoice. remainingBasic is
    without what its other notes already took from the CC. An invoice whose lines carry no rate of
    their own (purchase) has one rate, the one of its GST rows. used: from used_on_ccs, when at hand.
    """
    types, percent = gst_of(bill)
    own_rate = any(d2(getattr(i, "gst_percent", None)) > 0 for i in bill.items)
    out = {}
    for i in bill.items:
        if not i.cc_code:
            continue
        row = out.setdefault(i.cc_code.upper(), {"ccCode": i.cc_code, "ccName": i.cc_name, "basicAmount": ZERO, "gstRates": set()})
        row["basicAmount"] += d2(i.basic_amount)
        row["gstRates"].add(ZERO if not types else d2(i.gst_percent) if own_rate else percent)
    if used is None:
        used = used_on_ccs(kind, [bill.id], exclude_note).get(bill.id, {})
    for code, row in out.items():
        row["remainingBasic"] = max(row["basicAmount"] - d2(used.get(code)), ZERO)
        row["gstRates"] = sorted(row["gstRates"], reverse=True)
    return out


def invoice_detail(kind, bill, exclude_note=None, exclude_journal=None):
    """All a form needs about one invoice: figures, its CCs and how GST stands on it."""
    f = figures(kind, [bill], exclude_note, exclude_journal)[bill.id]
    types, percent = gst_of(bill)
    ccs = [{**c, "basicAmount": float(c["basicAmount"]), "remainingBasic": float(c["remainingBasic"]),
            "gstRates": [float(r) for r in c["gstRates"]], "gstPercent": float(c["gstRates"][0])}
           for c in accounts_of(kind, bill, exclude_note).values()]
    return {
        **_brief(kind, bill, f),
        "remainingBasic": float(max(d2(bill.basic_amount) - f["_note_basic"], ZERO)),
        "remainingGst": float(max(d2(bill.gst_amount) - f["_note_gst"], ZERO)),
        "nature": nature_of(kind, bill),                 # which reasons fit (reasons.FITS)
        "gstTypes": types, "gstPercent": float(percent) if types else 0.0,
        "ccs": ccs,
        "heldByCc": {str(k): float(v) for k, v in held_by_cc(kind, bill.id, exclude_journal).items() if v > 0},
    }


def get_invoice_detail(data):
    """?type&id[&excludeNoteId&excludeJournalId] (the document being edited is left out of the figures)"""
    try:
        kind = kind_of(data.get("type"))
        bill = get_invoice(kind, data.get("id") or 0)
        if not bill or bill.project_code != data.get("projectCode"):
            return res("Invoice not found in this project", [], 404)
        return res("Invoice fetched", invoice_detail(kind, bill, int(data.get("excludeNoteId") or 0) or None,
                                                     int(data.get("excludeJournalId") or 0) or None), 200)
    except ValueError as e:
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


def _cost_codes():
    """CC codes a COST reason may take: the same test the save makes (notes.py)."""
    from sqlalchemy.orm import joinedload
    from app.models.cc_code import CCCode
    from .notes import is_cost
    ccs = CCCode.query.options(joinedload(CCCode.group), joinedload(CCCode.pl_group)).filter(
        CCCode.status == "Active", CCCode.gst_account_type.is_(None))
    return [c.cc_code for c in ccs if not c.is_system and is_cost(c)]


def reason_list(data):
    try:
        rows = reason_rows(kind_of(data.get("type")))
        if any(r["account"] == COST for r in rows):
            codes = _cost_codes()
            rows = [{**r, "ccCodes": codes} if r["account"] == COST else r for r in rows]
        return res("Reasons fetched", rows, 200)
    except ValueError as e:
        return res(str(e), [], 400)


# ── what was made on an invoice ──────────────────────────────────

def _documents(kind, bill_ids):
    """(notes, journals) made on these invoices, cancelled ones left out."""
    from app.models.journalEntry import JournalEntryMaster as JE
    N, fk = NOTE[kind]
    notes = N.query.filter(fk.in_(bill_ids), N.workflow_status.notin_(DEAD)).order_by(N.id).all()
    journals = JE.query.filter(JE.ref_bill_type == REF[kind], JE.ref_bill_id.in_(bill_ids),
                               JE.workflow_status.notin_(DEAD)).order_by(JE.id).all()
    return notes, journals


def cut_rows(kind, bill_ids):
    """Notes and journals as rows of the payment history popup."""
    if not bill_ids:
        return []
    notes, journals = _documents(kind, bill_ids)
    party = {b: party_of(kind, get_invoice(kind, b)) for b in {j.ref_bill_id for j in journals}}
    blank = {"paymentRequestNo": None, "accountName": None, "utrVoucherNo": None}
    label = "Debit Note" if kind == "purchase" else "Credit Note"
    return [{**blank, "id": f"note-{n.id}", "receiptNo": n.debit_note_no if kind == "purchase" else n.credit_note_no,
             "paymentDate": fmt_date(n.entry_date), "paymentType": "note", "typeLabel": label, "paymentMode": label,
             "amount": float(n.total_amount or 0), "workflowStatus": n.workflow_status} for n in notes] + [
        {**blank, "id": f"journal-{j.id}", "receiptNo": j.voucher_no, "paymentDate": fmt_date(j.entry_date),
         "paymentType": "journal", "typeLabel": "Journal", "paymentMode": "Journal",
         "amount": float(journal_effect(kind, j, party[j.ref_bill_id].id if party[j.ref_bill_id] else None)),
         "workflowStatus": j.workflow_status} for j in journals]


def invoice_blockers(kind, bill_id):
    """Delete / send-back checks of an invoice: every live document that uses it."""
    from app.extensions import db
    bill = get_invoice(kind, bill_id)
    if not bill:
        return []
    notes, journals = _documents(kind, [bill.id])
    out = [{"doc_no": n.debit_note_no, "module_code": "DEBIT_NOTE", "label": "Debit Note", "record_id": n.id}
           if kind == "purchase" else
           {"doc_no": n.credit_note_no, "module_code": "CREDIT_NOTE", "label": "Credit Note", "record_id": n.id} for n in notes]
    out += [{"doc_no": j.voucher_no, "module_code": "JOURNAL_ENTRY", "label": "Journal Entry", "record_id": j.id}
            for j in journals]
    if kind == "purchase":
        # a payment over several bills names only the first one on its header
        from app.models.billPaymentReceipt import BillPaymentReceiptItem as I, BillPaymentReceiptMaster as M
        from app.models.purchaseBill import PurchaseBillItem as P
        rows = (db.session.query(M.id, M.receipt_no).join(I, I.receipt_id == M.id).join(P, P.id == I.pb_item_id)
                .filter(P.purchase_bill_id == bill.id, M.workflow_status.notin_(DEAD)).distinct())
        out += [{"doc_no": no, "module_code": "BILL_PAYMENT", "label": "Bill Payment Receipt", "record_id": i} for i, no in rows]
    else:
        from app.models.saleReceiptBilling import SaleReceiptBillingMaster as R
        rows = db.session.query(R.id, R.srb_no).filter(R.invoice_no == bill.sale_bill_no, R.project_code == bill.project_code,
                                                       R.workflow_status.notin_(DEAD))
        out += [{"doc_no": no, "module_code": "SALE_RECEIPT_BILLING", "label": "Sale Receipt Billing", "record_id": i}
                for i, no in rows]
    return out



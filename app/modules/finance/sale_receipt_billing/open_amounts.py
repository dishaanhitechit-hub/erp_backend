"""
What a client still owes on an invoice — one rule for the invoice picker, the
receipt rows and the save check.

    open = invoice total − received − credit notes − journals − received on its proforma

  * a Rejected / Cancelled receipt billing holds nothing;
  * a credit note, or a journal made on the invoice (TDS, retention, hold …), lowers what is due
    from the day it is saved (finance/invoices): two documents can't use the same amount;
  * money received against a PROFORMA of the same certified bill belongs to the
    tax invoice raised later (in the ledger it is already a credit on the client).
"""
from decimal import Decimal

from sqlalchemy import func

from app.extensions import db
from app.models.creditNote import CreditNoteMaster
from app.models.saleBill import SaleBillMaster, SaleBillSource
from app.models.saleReceiptBilling import SaleReceiptBillingMaster as SRB
from app.modules.finance.invoices.balance import notes_on
from app.modules.finance.invoices.journal_link import journal_cuts

DEAD = ("Rejected", "Cancelled")
ZERO = Decimal("0.00")


def d2(v):
    return Decimal(str(v or 0)).quantize(Decimal("0.01"))


def is_proforma(bill):
    return "proforma" in (bill.mode or "").lower()


def received_by_invoice(project_code, exclude_id=None, approved=None):
    """{invoice no: settled by receipts (basic + GST)}: any live status; approved=True / False for one half."""
    q = (db.session.query(SRB.invoice_no, func.sum(func.coalesce(SRB.basic_amount, 0) + func.coalesce(SRB.gst_amount, 0)))
         .filter(SRB.project_code == project_code, SRB.workflow_status.notin_(DEAD)))
    if approved is not None:
        q = q.filter((SRB.workflow_status == "Approved") if approved else (SRB.workflow_status != "Approved"))
    if exclude_id:
        q = q.filter(SRB.id != exclude_id)
    return {no: d2(v) for no, v in q.group_by(SRB.invoice_no)}


def received_on(project_code):
    """({sale bill id: received}, {sale bill id: receipt not approved yet}); money that came in on a
    proforma counts as received on its tax invoice."""
    going = received_by_invoice(project_code, approved=False)
    done, waiting = {}, {}
    for b, got, *_ in open_invoices(project_code):
        waiting[b.id] = min(going.get(b.sale_bill_no, ZERO), got)
        done[b.id] = got - waiting[b.id]
    return done, waiting


def _certified_of(bills):
    """{sale bill id: {certified bill ids behind it}}"""
    out = {b.id: ({b.certified_bill_id} if b.certified_bill_id else set()) for b in bills}
    if out:
        for sid, cert in (db.session.query(SaleBillSource.sale_bill_id, SaleBillSource.certified_bill_id)
                          .filter(SaleBillSource.sale_bill_id.in_(list(out)))):
            if cert:
                out[sid].add(cert)
    return out


def open_invoices(project_code, exclude_id=None):
    """
    [(bill, received, credit notes, journals, open)] of the project's approved invoices.
    `received` includes money moved from a proforma to its tax invoice; a
    proforma whose tax invoice has come is left out.
    """
    bills = (SaleBillMaster.query.filter_by(project_code=project_code, workflow_status="Approved")
             .order_by(SaleBillMaster.id).all())
    got = received_by_invoice(project_code, exclude_id)
    ids = [b.id for b in bills]
    notes = {k: v["total"] for k, v in notes_on("sale", ids).items()}
    journals = journal_cuts("sale", ids)
    certs = _certified_of(bills)
    received = {b.id: got.get(b.sale_bill_no, ZERO) for b in bills}

    def due(b):
        return d2(b.total_invoice_amount) - received[b.id] - notes.get(b.id, ZERO) - journals.get(b.id, ZERO)

    taxes, replaced = [b for b in bills if not is_proforma(b)], set()
    for p in (b for b in bills if is_proforma(b)):
        mine = [t for t in taxes if certs[t.id] & certs[p.id]]
        if not mine:
            continue
        replaced.add(p.id)
        left = received[p.id]
        for t in mine:
            part = min(left, max(due(t), ZERO))
            received[t.id] += part
            left -= part
    return [(b, received[b.id], notes.get(b.id, ZERO), journals.get(b.id, ZERO), due(b))
            for b in bills if b.id not in replaced]


def open_of_invoice(project_code, invoice_no, exclude_id=None):
    """(received, credit notes, journals, open) of one invoice, or None."""
    for b, *amounts in open_invoices(project_code, exclude_id):
        if b.sale_bill_no == invoice_no:
            return tuple(amounts)
    return None


def allocated_on_receipt(receipt_id, exclude_id=None):
    """Money of a receipt already matched to invoices (any live status)."""
    q = db.session.query(func.coalesce(func.sum(SRB.total_invoice_amount), 0)).filter(
        SRB.receipt_id == receipt_id, SRB.workflow_status.notin_(DEAD))
    if exclude_id:
        q = q.filter(SRB.id != exclude_id)
    return d2(q.scalar())


def save_problem(parent, project_code, invoice_no, settled, cash, exclude_id=None):
    """Why this receipt billing can't be saved, or None.
    settled = basic + GST taken off the invoice; cash = what the bank received."""
    if settled <= 0:
        return "Enter the amount received"
    state = open_of_invoice(project_code, invoice_no, exclude_id)
    if state is not None and settled > max(state[-1], ZERO) + 1:      # up to ₹1 is round off
        return (f"Amount {settled:,.2f} is more than what is due on invoice {invoice_no} ({max(state[-1], ZERO):,.2f})")
    total = d2(parent.total_amount) if parent else ZERO
    if total > 0:
        left = total - allocated_on_receipt(parent.id, exclude_id)
        if cash > left:
            return (f"Amount {cash:,.2f} is more than what is left on receipt {parent.receipt_no} "
                    f"({max(left, ZERO):,.2f} of {total:,.2f})")
    return None


def take_off_rows(bill, item_rows, gst_rows, project_code, exclude_id=None):
    """Lower the rows' balance by credit notes (same CC / GST type first), journals and
    money that came in on a proforma, so the rows add up to what is due."""
    def take(rows, amount, field):
        amount = d2(amount)
        for r in rows:
            part = min(max(amount, ZERO), max(d2(r["balanceAmount"]), ZERO))
            r["balanceAmount"] = float(d2(r["balanceAmount"]) - part)
            r[field] = float(d2(r.get(field)) + part)
            amount -= part
        return amount

    for r in item_rows + gst_rows:
        r.setdefault("creditNoteAmount", 0.0)
        r.setdefault("journalAmount", 0.0)
    left = ZERO
    for n in CreditNoteMaster.query.filter(CreditNoteMaster.sale_bill_id == bill.id,
                                           CreditNoteMaster.workflow_status.notin_(DEAD)):
        used = ZERO
        for i in n.items:
            left += take([r for r in item_rows if r["ccCode"] == i.cc_code], i.basic_amount, "creditNoteAmount")
            used += d2(i.basic_amount)
        for g in n.gst_lines:
            if g.is_selected:
                left += take([r for r in gst_rows if r["gstType"] == g.gst_type], g.gst_amount, "creditNoteAmount")
                used += d2(g.gst_amount)
        left += max(d2(n.total_amount) - used, ZERO)
    take(item_rows + gst_rows, left, "creditNoteAmount")
    take(item_rows + gst_rows, journal_cuts("sale", [bill.id]).get(bill.id, ZERO), "journalAmount")

    state = open_of_invoice(project_code, bill.sale_bill_no, exclude_id)
    own = received_by_invoice(project_code, exclude_id).get(bill.sale_bill_no, ZERO)
    if state and state[0] > own:
        take(item_rows + gst_rows, state[0] - own, "receivedAmount")

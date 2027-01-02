"""
What is still open on an invoice, one rule for payments, receipts, debit / credit notes, advance
adjustments and journals:

    open = invoice total − paid / received − advance adjusted − notes − journals (TDS, hold …)

Everything that is not Rejected / Cancelled counts, drafts too: an amount that is on one document
is locked for the others. The payment / receipt part lives in bill_payment/open_amounts.py and
sale_receipt_billing/open_amounts.py; they take the notes and journals from here.
"""
from decimal import Decimal

from sqlalchemy import func
from sqlalchemy.orm import joinedload, selectinload

from app.extensions import db
from app.models.brrMaster import BrrMaster
from app.models.creditNote import CreditNoteMaster
from app.models.debitNote import DebitNoteMaster
from app.models.ogSaleOrder import OgSaleOrderMaster
from app.models.purchaseBill import PurchaseBillMaster
from app.models.saleBill import SaleBillMaster, SaleBillSource
from .journal_link import DEAD, LABEL, ZERO, d2, held_by_cc, journal_split  # noqa: F401 (held_by_cc: re-exported)

MODEL = {"purchase": PurchaseBillMaster, "sale": SaleBillMaster}
NOTE = {"purchase": (DebitNoteMaster, DebitNoteMaster.purchase_bill_id),
        "sale": (CreditNoteMaster, CreditNoteMaster.sale_bill_id)}


def is_proforma(bill):
    return "proforma" in (bill.mode or "").lower()


def notes_on(kind, bill_ids, exclude_id=None):
    """{invoice id: {basic, gst, total, waiting}} of its debit / credit notes; waiting = the part of
    total that is not approved yet."""
    ids = {int(i) for i in bill_ids if i}
    if not ids:
        return {}
    N, fk = NOTE[kind]
    waiting = func.sum(db.case((N.workflow_status == "Approved", 0), else_=N.total_amount))
    q = (db.session.query(fk, func.sum(N.basic_amount), func.sum(N.gst_amount), func.sum(N.total_amount), waiting)
         .filter(fk.in_(ids), N.workflow_status.notin_(DEAD)))
    if exclude_id:
        q = q.filter(N.id != exclude_id)
    return {i: {"basic": d2(b), "gst": d2(g), "total": d2(t), "waiting": d2(w)} for i, b, g, t, w in q.group_by(fk)}


# ── invoices ─────────────────────────────────────────────────────

def _query(kind):
    if kind == "purchase":
        return PurchaseBillMaster.query.options(
            joinedload(PurchaseBillMaster.vendor),
            joinedload(PurchaseBillMaster.brr).joinedload(BrrMaster.order),
            joinedload(PurchaseBillMaster.brr).joinedload(BrrMaster.pw_order))
    return SaleBillMaster.query.options(
        joinedload(SaleBillMaster.og_so).joinedload(OgSaleOrderMaster.debtor),
        selectinload(SaleBillMaster.sources).joinedload(SaleBillSource.og_so))


def get_invoice(kind, invoice_id):
    return MODEL[kind].query.get(int(invoice_id))


def lock_invoice(kind, invoice_id, project_code):
    """The approved tax invoice, locked until the end of the transaction. ValueError says what is wrong."""
    bill = MODEL[kind].query.filter_by(id=int(invoice_id)).with_for_update().first()
    if not bill or bill.project_code != project_code:
        raise ValueError(f"{LABEL[kind].capitalize()} not found in this project")
    return check_usable(kind, bill)


def check_usable(kind, bill):
    name, no = LABEL[kind].capitalize(), invoice_no(kind, bill)
    if bill.workflow_status != "Approved":
        raise ValueError(f"{name} {no} is {bill.workflow_status}: only an approved invoice can be used")
    if is_proforma(bill):
        raise ValueError(f"{no} is a proforma, not a tax invoice")
    return bill


def find_by_no(kind, project_code, numbers, lock=False):
    """Invoices of a project with these numbers, whatever their status. Excel drops leading zeros
    (001 → 1), so the numbers are compared without them. lock: until the end of the transaction."""
    return find_in_sites(kind, {project_code: numbers}, lock)


def find_in_sites(kind, numbers, lock=False):
    """find_by_no for {project: numbers} at once: a number only counts in its own project."""
    M = MODEL[kind]
    no = func.ltrim(func.upper(M.purchase_bill_no if kind == "purchase" else M.sale_bill_no), "0")
    pairs = []
    for project_code, some in numbers.items():
        wanted = {str(n).strip().upper().lstrip("0") for n in some if str(n or "").strip()}
        if wanted:
            pairs.append(db.and_(M.project_code == project_code, no.in_(wanted)))
    if not pairs:
        return []
    ids = db.session.query(M.id).filter(db.or_(*pairs)).order_by(M.id)
    ids = [i for i, in (ids.with_for_update() if lock else ids)]
    return _query(kind).filter(M.id.in_(ids)).populate_existing().all() if ids else []


def invoice_no(kind, bill):
    return bill.purchase_bill_no if kind == "purchase" else bill.sale_bill_no


def active_invoices(kind, project_code, party_id=None):
    """Approved tax invoices of a project (or of a list of projects), newest first."""
    M = MODEL[kind]
    codes = [project_code] if isinstance(project_code, str) else list(project_code)
    q = _query(kind).filter(M.project_code.in_(codes), M.workflow_status == "Approved",
                            ~func.lower(func.coalesce(M.mode, "")).contains("proforma"))
    if party_id:
        q = (q.filter(M.vendor_id == int(party_id)) if kind == "purchase" else
             q.filter(M.og_so.has(OgSaleOrderMaster.debtor_id == int(party_id))))
    return q.order_by(M.id.desc()).all()


def party_of(kind, bill):
    return bill.vendor if kind == "purchase" else (bill.og_so.debtor if bill.og_so else None)


def invoice_date(kind, bill):
    """The day the invoice stands in the accounts: nothing can be taken off it before."""
    return bill.processing_date if kind == "purchase" else bill.invoice_date


def figures(kind, bills, exclude_note=None, exclude_journal=None):
    """{invoice id: amounts} for many invoices in a fixed number of queries."""
    ids = [b.id for b in bills]
    notes, (held, held_soon) = notes_on(kind, ids, exclude_note), journal_split(kind, ids, exclude_journal)
    if kind == "purchase":
        from app.modules.finance.advance_adjustment.service import adjusted_by_bill
        from app.modules.finance.bill_payment.open_amounts import payments_on_bills
        paid, in_progress = payments_on_bills(ids)
        advance = adjusted_by_bill(ids)
    else:
        from app.modules.finance.sale_receipt_billing.open_amounts import received_on
        paid, in_progress = {}, {}
        for project in {b.project_code for b in bills}:
            done, going = received_on(project)
            paid.update(done)
            in_progress.update(going)
        advance = {}
    out = {}
    for b in bills:
        total, n = d2(b.total_invoice_amount), notes.get(b.id, {})
        p, g, a = d2(paid.get(b.id)), d2(in_progress.get(b.id)), d2(advance.get(b.id))
        j, note = held.get(b.id, ZERO) + held_soon.get(b.id, ZERO), n.get("total", ZERO)
        party = party_of(kind, b)
        still = total - p - g - a - note - j
        out[b.id] = {
            "invoiceId": b.id, "invoiceNo": invoice_no(kind, b),
            "partyId": party.id if party else None, "partyName": party.ledger_name if party else None,
            "partyGstin": (party.gstin or "") if party else "",
            "totalAmount": float(total), "paidAmount": float(p), "inProgressAmount": float(g),
            "advanceAmount": float(a), "noteAmount": float(note), "journalAmount": float(j),
            "remainingAmount": float(max(still, ZERO)),
            # locked: on documents that are not approved yet; held: what approved journals can still give back
            "lockedAmount": float(g + n.get("waiting", ZERO) + held_soon.get(b.id, ZERO)),
            "heldAmount": float(max(held.get(b.id, ZERO), ZERO)),
            "_date": invoice_date(kind, b), "_open": still,
            "_note_basic": n.get("basic", ZERO), "_note_gst": n.get("gst", ZERO),
        }
    return out


def public(f):
    return {k: v for k, v in f.items() if not k.startswith("_")}


def settle_notes(notes, item_rows, gst_rows, take):
    """
    Put notes on the rows of their invoice (payment and receipt screens). A note is settled with its whole
    value, GST included, against the BASIC of the invoice: first the row of its own CC, then the other
    basic rows; the GST rows only take what the basic can't hold (a note on the full invoice). The ledger
    is not touched by this: there the note's GST is on the GST account and only its basic on the CC.

    take(rows, amount) lowers the rows' balance and gives back what did not fit.
    """
    left = ZERO
    for n in notes:
        rest = d2(n.total_amount)
        for i in n.items:
            part = min(d2(i.total_amount), rest)
            rest -= part
            left += take([r for r in item_rows if r.get("ccCode") == i.cc_code], part)
        left += rest
    take(item_rows + gst_rows, left)

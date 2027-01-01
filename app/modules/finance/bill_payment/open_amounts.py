"""
What is still payable on a purchase bill / journal — one rule for every screen
(payment picker, payment rows, advance adjustment, payment history).

Purchase bill
    open = invoice total − paid − in progress − advance adjusted − debit notes − journals
  * paid / in progress come from the bill's OWN rows, so one payment covering
    several bills is counted on each of them, not only on the first.
  * a Cancelled or Rejected payment holds nothing.
  * a debit note, or a journal made on the bill (TDS, hold …), lowers what is payable
    from the day it is saved (finance/invoices): two documents can't use the same amount.
  * money already paid against a PROFORMA of the same BRR counts on the vendor's
    tax bill (the ledger has it as a debit on the vendor), so it is not asked twice.

Journal
    payable to a vendor = that vendor's Cr lines, not the total debit: in
    Dr expense 1,00,000 / Cr vendor 99,000 / Cr TDS 1,000 the vendor gets 99,000.
    Single entry (no Cr line) = total debit, paid directly as the expense.
"""
from decimal import Decimal

from sqlalchemy import func

from app.extensions import db
from app.models.billPaymentReceipt import (
    BillPaymentReceiptGst, BillPaymentReceiptItem, BillPaymentReceiptMaster,
)
from app.models.purchaseBill import PurchaseBillItem, PurchaseBillMaster

DEAD = ("Rejected", "Cancelled")
TWO = Decimal("0.01")
ZERO = Decimal("0.00")


def d2(v):
    return Decimal(str(v or 0)).quantize(TWO)


def split_by_weight(total, weights):
    """{key: part} of `total` in proportion to {key: weight}; parts add up exactly."""
    total = d2(total)
    weights = {k: Decimal(str(w)) for k, w in weights.items() if Decimal(str(w or 0)) > 0}
    whole = sum(weights.values(), ZERO)
    if not weights or total <= 0:
        return {}
    keys, out, used = list(weights), {}, ZERO
    for i, k in enumerate(keys):
        part = total - used if i == len(keys) - 1 else (total * weights[k] / whole).quantize(TWO)
        out[k], used = part, used + part
    return out


# ── purchase bills ──────────────────────────────────────────────────────────

def payments_on_bills(bill_ids, exclude_id=None):
    """({bill id: approved}, {bill id: in progress}) — amount settled on the bill
    (basic + GST rows, before the payment's own discount / round off), plus what
    was paid against a proforma of the same BRR."""
    ids = {int(i) for i in bill_ids if i}
    paid, inprog = _own_payments(ids, exclude_id)
    proforma_of = proformas_behind(ids)            # {tax bill: [proforma bills]}
    if proforma_of:
        p_paid, p_prog = _own_payments({p for ps in proforma_of.values() for p in ps}, exclude_id)
        for bill_id, ps in proforma_of.items():
            for box, src in ((paid, p_paid), (inprog, p_prog)):
                extra = sum(src.get(p, 0.0) for p in ps)
                if extra:
                    box[bill_id] = round(box.get(bill_id, 0.0) + extra, 2)
    return paid, inprog


def _bills_by_brr(brr_ids):
    """{brr id: ([approved tax bill ids], [approved proforma ids])}, oldest first."""
    out = {}
    for bid, brr_id, mode in (db.session.query(PurchaseBillMaster.id, PurchaseBillMaster.brr_id, PurchaseBillMaster.mode)
                              .filter(PurchaseBillMaster.brr_id.in_(brr_ids),
                                      PurchaseBillMaster.workflow_status == "Approved")
                              .order_by(PurchaseBillMaster.id)):
        out.setdefault(brr_id, ([], []))[1 if _is_proforma(mode) else 0].append(bid)
    return out


def proformas_behind(ids):
    if not ids:
        return {}
    brr_ids = {b for (b,) in db.session.query(PurchaseBillMaster.brr_id)
               .filter(PurchaseBillMaster.id.in_(ids), PurchaseBillMaster.brr_id.isnot(None))}
    if not brr_ids:
        return {}
    return {tax[0]: pro for tax, pro in _bills_by_brr(brr_ids).values() if tax and pro and tax[0] in ids}


def replaced_proformas(bills):
    """Ids of proforma bills whose BRR now has an approved tax bill: they are no
    longer payable themselves."""
    pro = {b.id: b.brr_id for b in bills if _is_proforma(b.mode) and b.brr_id}
    if not pro:
        return set()
    have = {brr for brr, (tax, _) in _bills_by_brr(set(pro.values())).items() if tax}
    return {bid for bid, brr in pro.items() if brr in have}


def _own_payments(ids, exclude_id=None):
    """({bill id: approved}, {bill id: in progress}) from the bill's own payment rows."""
    paid, inprog = {}, {}
    for bill_id, _, status, amount in payment_parts(ids, exclude_id):
        box = paid if status == "Approved" else inprog
        box[bill_id] = box.get(bill_id, 0.0) + amount
    return ({k: round(v, 2) for k, v in paid.items()}, {k: round(v, 2) for k, v in inprog.items()})


def payment_parts(ids, exclude_id=None):
    """[(bill id, payment id, status, amount)]: what each live payment pays on each of these bills (basic and
    GST rows apart)."""
    ids = {int(i) for i in ids if i}
    if not ids:
        return []
    M, I, G = BillPaymentReceiptMaster, BillPaymentReceiptItem, BillPaymentReceiptGst
    live = [M.workflow_status.notin_(DEAD), func.coalesce(M.payment_type, "bill") != "advance"]
    if exclude_id:
        live.append(M.id != exclude_id)
    out = []

    def add(bill_id, payment_id, status, amount):
        if bill_id in ids and amount:
            out.append((bill_id, payment_id, status, float(amount)))

    # basic rows: by the bill each row belongs to
    for row in (db.session.query(PurchaseBillItem.purchase_bill_id, M.id, M.workflow_status, func.sum(I.current_amount))
                .join(I, I.pb_item_id == PurchaseBillItem.id).join(M, M.id == I.receipt_id)
                .filter(PurchaseBillItem.purchase_bill_id.in_(ids), *live)
                .group_by(PurchaseBillItem.purchase_bill_id, M.id, M.workflow_status)):
        add(*row)
    # old rows that carry no bill row: they belong to the payment's own bill
    for row in (db.session.query(M.purchase_bill_id, M.id, M.workflow_status, func.sum(I.current_amount))
                .join(I, I.receipt_id == M.id)
                .filter(M.purchase_bill_id.in_(ids), I.pb_item_id.is_(None), I.je_line_id.is_(None), *live)
                .group_by(M.purchase_bill_id, M.id, M.workflow_status)):
        add(*row)
    # GST rows: "<bill id>:IGST" on a multi-bill payment, plain "IGST" on a single one
    prefixed = db.or_(*[G.gst_type.like(f"{i}:%") for i in ids])
    for gst_type, own_bill, payment_id, status, amount in (
            db.session.query(G.gst_type, M.purchase_bill_id, M.id, M.workflow_status, G.current_amount)
            .join(M, M.id == G.receipt_id)
            .filter(G.is_selected.is_(True), *live,
                    db.or_(db.and_(M.purchase_bill_id.in_(ids), ~G.gst_type.contains(":")), prefixed))):
        head = (gst_type or "").split(":", 1)[0] if ":" in (gst_type or "") else None
        add(int(head) if head and head.isdigit() else own_bill, payment_id, status, amount)
    return out


def _is_proforma(mode):
    return "proforma" in (mode or "").lower()


def debit_notes_on_bills(bills):
    """{bill id: debit note total}."""
    from app.modules.finance.invoices.balance import notes_on
    return {i: float(n["total"]) for i, n in notes_on("purchase", [b.id for b in bills]).items()}


def journals_on_bills(bills):
    """{bill id: amount journals made on the bill take off it}."""
    from app.modules.finance.invoices.journal_link import journal_cuts
    return {i: float(v) for i, v in journal_cuts("purchase", [b.id for b in bills]).items()}


def cuts_on_bills(bills):
    """{bill id: debit notes + journals}."""
    notes, journals = debit_notes_on_bills(bills), journals_on_bills(bills)
    return {i: round(notes.get(i, 0.0) + journals.get(i, 0.0), 2) for i in {*notes, *journals}}


def take_off_cuts(bill, item_rows, gst_rows):
    """
    Lower `balanceAmount` of a bill's rows by its debit notes (`debitNoteAmount`: first the rows of
    the same CC / GST type, what is left over on the others) and journals (`journalAmount`).
    Money paid against a proforma of the same BRR is taken off the same way and shown in `paidAmount`.
    """
    from app.models.debitNote import DebitNoteMaster
    for r in item_rows + gst_rows:
        r.setdefault("debitNoteAmount", 0.0)
        r.setdefault("journalAmount", 0.0)

    def take(rows, amount, field="debitNoteAmount"):
        amount = d2(amount)
        for r in rows:
            if amount <= 0:
                break
            part = min(amount, max(d2(r["balanceAmount"]), ZERO))
            r["balanceAmount"] = float(d2(r["balanceAmount"]) - part)
            r[field] = float(d2(r.get(field)) + part)
            amount -= part
        return amount

    left = ZERO
    for n in DebitNoteMaster.query.filter(DebitNoteMaster.purchase_bill_id == bill.id,
                                          DebitNoteMaster.workflow_status.notin_(DEAD)):
        got = ZERO
        for i in n.items:
            left += take([r for r in item_rows if r.get("ccCode") == i.cc_code], i.basic_amount)
            got += d2(i.basic_amount)
        for g in n.gst_lines:
            if g.is_selected:
                left += take([r for r in gst_rows if (r.get("gstType") or "").split(":", 1)[-1] == g.gst_type],
                             g.gst_amount)
                got += d2(g.gst_amount)
        left += max(d2(n.total_amount) - got, ZERO)
    take(item_rows + gst_rows, left)
    take(item_rows + gst_rows, journals_on_bills([bill]).get(bill.id, 0), "journalAmount")

    pro = proformas_behind({bill.id}).get(bill.id)
    if pro:
        paid, inprog = _own_payments(set(pro))
        take(item_rows + gst_rows, sum(paid.values()) + sum(inprog.values()), "paidAmount")


# ── journals ────────────────────────────────────────────────────────────────

def is_single_entry(je):
    """Dr lines only: no creditor, the payment itself books the expense."""
    return not any(l.dr_cr == "Cr" for l in je.lines)


def journal_payable(je, vendor_id=None):
    """Amount a voucher payment can settle: the vendor's Cr lines (every vendor
    when none is given); the whole voucher for single entry. A hold given back on an
    invoice is paid through that invoice, not here."""
    from app.modules.finance.invoices.journal_link import is_paid_through_invoice
    if is_single_entry(je):
        return d2(sum((d2(l.debit_amount) for l in je.lines), ZERO))
    return d2(sum((d2(l.credit_amount) for l in je.lines
                   if l.dr_cr == "Cr" and l.vendor_id and (not vendor_id or l.vendor_id == int(vendor_id))
                   and not is_paid_through_invoice(je, l)), ZERO))


def journal_shares(je, vendor_id=None):
    """{Dr CC line id: part payable on it}. Equal to the line's own amount when
    the vendor is the only creditor."""
    dr = {l.id: d2(l.debit_amount) for l in sorted(je.lines, key=lambda x: x.id)
          if l.dr_cr == "Dr" and l.account_type == "CC"}
    payable = journal_payable(je, vendor_id)
    if payable == sum(dr.values(), ZERO):
        return dr
    return split_by_weight(payable, dr)


def first_creditor(je):
    """The Cr line that names the vendor to pay (TDS / other CC lines skipped)."""
    cr = [l for l in sorted(je.lines, key=lambda x: x.sl_no or 0) if l.dr_cr == "Cr"]
    return next((l for l in cr if l.vendor_id), cr[0] if cr else None)


def payments_on_journal(je_id, vendor_id):
    """Settled / in progress on one journal for one vendor, from the payment rows
    (one payment may cover several journals)."""
    from app.models.journalEntry import JournalEntryLine
    M, I = BillPaymentReceiptMaster, BillPaymentReceiptItem
    live = (M.payment_type == "voucher", M.vendor_id == vendor_id, M.workflow_status.notin_(DEAD))
    rows = (db.session.query(func.coalesce(func.sum(I.current_amount), 0))
            .join(M, M.id == I.receipt_id).join(JournalEntryLine, JournalEntryLine.id == I.je_line_id)
            .filter(JournalEntryLine.journal_id == je_id, *live).scalar())
    old = (db.session.query(func.coalesce(func.sum(I.current_amount), 0)).join(M, M.id == I.receipt_id)
           .filter(M.journal_entry_id == je_id, I.je_line_id.is_(None), *live).scalar())
    return d2(rows) + d2(old)

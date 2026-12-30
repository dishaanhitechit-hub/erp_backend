"""
Fund Heads — where a receipt's money goes: loans first, then the percentage split.

A Sale Receipt of project P into bank / cash account B is divided like this:
  1. P's open loans are repaid, oldest first, no approval needed. That part of
     the receipt goes to the head that borrowed (fund_head_allocations row with
     is_loan_repayment) and moves on to the lender at once through an approved
     REPAYMENT transfer (auto_receipt_id = the receipt).
  2. The rest goes to the heads the user chose, else by the project's saved
     percentages for that account (FundHeadPercent).

A loan lives in one account and is repaid there: a receipt in another bank does
not put any money where the loan has to be paid from.

Editing a receipt re-plans its repayments only when its amount or account
changes; deleting it cancels them first (cancel_repayments), so the loan is owed
again. Neither works once the lender has spent the money it got back.
"""
import uuid as _uuid
from collections import defaultdict, namedtuple
from datetime import date, datetime
from decimal import ROUND_DOWN, Decimal

from sqlalchemy import func

from app.utils.date_utils import today_ist
from app.extensions import db
from app.models.fundHead import FundHead, FundHeadAllocation, FundHeadPercent, FundHeadTransfer

from .ledger import (
    TWO, FundHeadError, _receipt_bank, active_auto_repayments, doc_amount, fmt_inr, money, parse_split,
)

ZERO = Decimal("0.00")
HUNDRED = Decimal("100")

# borrower / lender = (head_id, project_code, bank_cash_id); the account is the same on both sides
Repayment = namedtuple("Repayment", "borrower lender amount")
OpenLoan = namedtuple("OpenLoan", "transfer borrower lender outstanding")


def next_transfer_no():
    last = db.session.query(FundHeadTransfer.transfer_no).order_by(FundHeadTransfer.id.desc()).first()
    n = 0
    if last and last[0] and last[0][3:].isdigit():
        n = int(last[0][3:])
    return f"FHT{n + 1:05d}"


# ══════════════════════════════════════════════════════════════════
# LOANS
# ══════════════════════════════════════════════════════════════════

def open_loans(borrower_project, exclude_receipt_id=None):
    """Approved loans this project still owes, oldest first (what was repaid settles the oldest loan first)."""
    T = FundHeadTransfer
    with db.session.no_autoflush:
        loans = T.query.filter(T.workflow_status == "Approved", T.transfer_type == "LOAN",
                               T.to_project_code == borrower_project).order_by(T.transfer_date, T.id).all()
        if not loans:
            return []
        q = db.session.query(T.from_head_id, T.to_head_id, T.to_project_code, T.bank_cash_id, func.sum(T.amount)).filter(
            T.workflow_status == "Approved", T.transfer_type == "REPAYMENT", T.project_code == borrower_project)
        if exclude_receipt_id:
            q = q.filter(db.or_(T.auto_receipt_id.is_(None), T.auto_receipt_id != exclude_receipt_id))
        repaid = defaultdict(lambda: ZERO)
        for f, to, to_proj, bank, amt in q.group_by(T.from_head_id, T.to_head_id, T.to_project_code,
                                                    T.bank_cash_id).all():
            repaid[(f, to, to_proj, bank)] = money(amt)
    out = []
    for t in loans:
        key = (t.to_head_id, t.from_head_id, t.project_code, t.bank_cash_id)
        amt = money(t.amount)
        settled = min(amt, repaid[key])
        repaid[key] -= settled
        if amt > settled:
            out.append(OpenLoan(t, (t.to_head_id, t.to_project_code, t.bank_cash_id),
                                (t.from_head_id, t.project_code, t.bank_cash_id), amt - settled))
    return out


def _payable_from(loan, bank_cash_id):
    return loan.transfer.bank_cash_id == int(bank_cash_id) and all(
        (h.status or "Active") == "Active" and h.usable_from(bank_cash_id)
        for h in (loan.transfer.from_head, loan.transfer.to_head))


def plan_repayments(project_code, bank_cash_id, amount, receipt=None, lock=False):
    """
    (repayments, loans that this account cannot repay) for `amount` received now.
    With a saved receipt: what it should have repaid — its own repayments do not
    count as already paid, and loans approved after it was entered are left alone.
    """
    amount = money(amount)
    if not project_code or not bank_cash_id or amount <= 0:
        return [], []
    loans = open_loans(project_code, exclude_receipt_id=receipt.id if receipt is not None else None)
    if loans and lock:       # two receipts at once must not repay the same loan twice
        ids = sorted({x.borrower[0] for x in loans})
        with db.session.no_autoflush:
            db.session.query(FundHead.id).filter(FundHead.id.in_(ids)).order_by(FundHead.id).with_for_update().all()
        loans = open_loans(project_code, exclude_receipt_id=receipt.id if receipt is not None else None)
    if receipt is not None and receipt.created_at:
        loans = [x for x in loans
                 if not x.transfer.final_approved_at or x.transfer.final_approved_at <= receipt.created_at]
    left, by_pair, skipped = amount, {}, []
    for x in loans:
        if not _payable_from(x, bank_cash_id):
            skipped.append(x)
            continue
        take = min(left, x.outstanding)
        if take > 0:
            by_pair[(x.borrower, x.lender)] = by_pair.get((x.borrower, x.lender), ZERO) + take
            left -= take
    return [Repayment(b, l, a) for (b, l), a in by_pair.items()], skipped


def _made_by(receipt):
    """{(borrower, lender): transfer} already made by this receipt."""
    return {((t.from_head_id, t.project_code, t.bank_cash_id), (t.to_head_id, t.to_project_code, t.bank_cash_id)): t
            for t in active_auto_repayments(receipt.id)} if receipt.id else {}


def existing_repayments(receipt):
    return [Repayment(b, l, money(t.amount)) for (b, l), t in _made_by(receipt).items()]


def cancel_repayments(receipt, user_id=None, keep=None):
    """Take back what this receipt repaid; the ledger reverses the entries and the loan is owed again."""
    for key, t in _made_by(receipt).items():
        if keep and keep(key, t):
            continue
        t.workflow_status, t.status, t.updated_by = "Cancelled", "Inactive", user_id
        db.session.flush()      # one by one: each balance check must see the one before


def repayments_for_edit(receipt, bank_cash_id, amount, user_id=None, write=False):
    """
    Repayments the edited receipt should have. Same amount and account → unchanged.
    write=True also cancels the ones that no longer fit (post_repayments adds the new ones).
    """
    if money(amount) == doc_amount(receipt) and (bank_cash_id or None) == (_receipt_bank(receipt) or None):
        return existing_repayments(receipt), []
    plan, skipped = plan_repayments(receipt.project_code, bank_cash_id, amount, receipt=receipt, lock=write)
    if write:
        want = {(p.borrower, p.lender): p.amount for p in plan}
        cancel_repayments(receipt, user_id, keep=lambda key, t: want.get(key) == money(t.amount))
    return plan, skipped


def post_repayments(receipt, repayments, user_id):
    """Make the automatic REPAYMENT transfers of a flushed receipt (those it does not have yet)."""
    done = _made_by(receipt)
    for p in repayments:
        if (p.borrower, p.lender) in done:
            continue
        now = datetime.utcnow()
        db.session.add(FundHeadTransfer(
            transfer_no=next_transfer_no(), transfer_uuid=str(_uuid.uuid4()),
            transfer_date=receipt.entry_date or today_ist(), transfer_type="REPAYMENT",
            project_code=p.borrower[1], from_head_id=p.borrower[0],
            to_project_code=p.lender[1], to_head_id=p.lender[0], bank_cash_id=p.borrower[2], amount=p.amount,
            reason=f"Automatic loan repayment from Sale Receipt {receipt.receipt_no}",
            auto_receipt_id=receipt.id, workflow_status="Approved", current_level=0, locked=True, status="Active",
            submitted_by=user_id, submitted_at=now, approved_by=user_id, final_approved_at=now,
            created_by=user_id, updated_by=user_id))
        db.session.flush()      # one by one: the next number comes from the last saved row


# ══════════════════════════════════════════════════════════════════
# PERCENTAGE SPLIT
# ══════════════════════════════════════════════════════════════════

def percent_rows(project_code, bank_cash_id):
    if not project_code or not bank_cash_id:
        return []
    with db.session.no_autoflush:
        return FundHeadPercent.query.filter_by(project_code=project_code, bank_cash_id=int(bank_cash_id)) \
            .order_by(FundHeadPercent.sl_no, FundHeadPercent.id).all()


def divide(amount, percents):
    """[(head_id, percent)] → [(head_id, amount)] adding up to `amount` exactly (odd paise go to the biggest share)."""
    amount = money(amount)
    if amount <= 0 or not percents:
        return []
    parts = [[hid, (amount * Decimal(str(p)) / HUNDRED).quantize(TWO, rounding=ROUND_DOWN)] for hid, p in percents]
    biggest = max(range(len(parts)), key=lambda i: Decimal(str(percents[i][1])))
    parts[biggest][1] += amount - sum(a for _, a in parts)
    return [(hid, a) for hid, a in parts if a > 0]


def default_parts(project_code, bank_cash_id, amount):
    """The project's percentage split of `amount`; [] when none is saved or one of its heads cannot be used now."""
    rows = percent_rows(project_code, bank_cash_id)
    if any((r.head.status or "Active") != "Active" or not r.head.usable_from(bank_cash_id) for r in rows):
        return []
    return divide(amount, [(r.head_id, r.percent) for r in rows])


# ══════════════════════════════════════════════════════════════════
# RECEIPT PARTS
# ══════════════════════════════════════════════════════════════════

def apply_receipt_parts(receipt, data, repayments, use_default=False):
    """
    Write the receipt's parts: the loan repayments, then the user's heads for the REST.
      fundHeadSplit [2+ rows]          → must add up to the rest
      fundHeadSplit [1 row] / fundHeadId → that head gets the whole rest
      neither sent                     → keep the present heads (edit)
      nothing chosen and use_default   → the project's percentages
    Raises FundHeadError.
    """
    data = data or {}
    loan_total = sum((p.amount for p in repayments), ZERO)
    rest = doc_amount(receipt) - loan_total
    chosen = parse_split(data.get("fundHeadSplit"))
    if not chosen and data.get("fundHeadId"):
        chosen = [(int(data["fundHeadId"]), rest)]
    elif not chosen and "fundHeadId" not in data and "fundHeadSplit" not in data:
        chosen = [(a.head_id, money(a.amount)) for a in receipt.fund_splits if not a.is_loan_repayment]
        if not chosen and receipt.fund_head_id and not receipt.fund_splits:
            chosen = [(receipt.fund_head_id, rest)]
    if not chosen and use_default:
        chosen = default_parts(receipt.project_code, _receipt_bank(receipt), rest)

    if rest <= 0:
        chosen = []                      # the loans took everything
    elif len(chosen) == 1:
        chosen = [(chosen[0][0], rest)]
    elif chosen and loan_total > 0:
        total = sum((a for _, a in chosen), ZERO)
        if total != rest:
            raise FundHeadError(
                f"{fmt_inr(loan_total)} of this receipt first repays loans, so {fmt_inr(rest)} is left to divide — "
                f"the split adds up to {fmt_inr(total)}")

    if not repayments and len(chosen) <= 1:
        receipt.fund_splits[:] = []
        receipt.fund_head_id = chosen[0][0] if chosen else None
        return
    parts = [(p.borrower[0], p.amount, True) for p in repayments] + [(h, a, False) for h, a in chosen]
    receipt.fund_splits[:] = [FundHeadAllocation(head_id=h, amount=a, is_loan_repayment=loan, sl_no=i)
                              for i, (h, a, loan) in enumerate(parts, start=1)]
    receipt.fund_head_id = chosen[0][0] if chosen else parts[0][0]

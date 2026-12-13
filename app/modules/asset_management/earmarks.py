"""Earmarks (C1/C2, ASSET_MANAGEMENT_PLAN.md §4.3).

A borrower's new purchase of an Asset Code it owes is reserved to repay its
open loans: B/B AVAILABLE → B/B EARMARKED, and a draft Loan Return (one per
loan) is prepared from it. Order across loans: overdue first, then oldest
issue date, then loan id.

  on_borrower_grn()   GRN approval hook (purchase GRNs, after registration)
  release()           earmark back to AVAILABLE (edit of the return, override,
                      rejected return, GRN reversal)
  release_for_grn()   GRN reback / cancel: free earmarks of its batches
"""
from datetime import date, datetime
from decimal import Decimal

from app.extensions import db
from app.models.assetMgmt import (
    AssetBatch, AssetEarmark, AssetLoan, AssetLoanLine, AssetLoanReturn, AssetLoanReturnLine, AssetUnit,
)

from .common import AssetError, d
from .loans import RETURNABLE, returnable
from .positions import Slot, move, slot
from .registration import is_individual


def active_earmarked(loan_line_id):
    return d(db.session.query(db.func.coalesce(db.func.sum(AssetEarmark.qty), 0))
             .filter(AssetEarmark.loan_line_id == loan_line_id, AssetEarmark.status == "ACTIVE").scalar())


def need(ll):
    """What this loan line can still take from new stock."""
    # earmarks linked to a submitted return are already counted as in flight
    linked = d(db.session.query(db.func.coalesce(db.func.sum(AssetEarmark.qty), 0))
               .join(AssetLoanReturnLine, AssetLoanReturnLine.earmark_id == AssetEarmark.id)
               .join(AssetLoanReturn, AssetLoanReturn.id == AssetLoanReturnLine.return_id)
               .filter(AssetEarmark.loan_line_id == ll.id, AssetEarmark.status == "ACTIVE",
                       db.or_(AssetLoanReturn.workflow_status.like("Pending%"),
                              AssetLoanReturn.workflow_status == "Approved")).scalar())
    return returnable(ll) - (active_earmarked(ll.id) - linked)


def open_lines_for(borrower, asset_code):
    """C2 order: overdue first, then issue date, then loan id."""
    today = date.today()
    rows = (db.session.query(AssetLoanLine, AssetLoan)
            .join(AssetLoan, AssetLoan.id == AssetLoanLine.loan_id)
            .filter(AssetLoan.borrower_project_code == borrower, AssetLoan.status.in_(RETURNABLE),
                    AssetLoanLine.asset_code == asset_code)
            .all())
    rows.sort(key=lambda r: (0 if (r[1].expected_return_date and r[1].expected_return_date < today) else 1,
                             r[1].issue_date, r[1].id, r[0].id))
    # lock in id order (no deadlocks), keep the C2 order
    ids = sorted(r[0].id for r in rows)
    if ids:
        AssetLoanLine.query.filter(AssetLoanLine.id.in_(ids)).order_by(AssetLoanLine.id) \
            .populate_existing().with_for_update().all()
    return rows


def _earmark(ll, loan, batch, qty, unit_id, user_id, ref_no, grn_item_id=None, override_remark=None):
    em = AssetEarmark(loan_line_id=ll.id, grn_item_id=grn_item_id, batch_id=batch.id, unit_id=unit_id,
                      qty=qty, status="ACTIVE", is_override=bool(override_remark),
                      override_remark=override_remark, created_by=user_id)
    db.session.add(em)
    db.session.flush()
    b = loan.borrower_project_code
    move(batch, qty, txn_type="EARMARK", ref_type="EARMARK", ref_id=em.id, ref_no=ref_no,
         src=slot(b), dst=Slot(b, b, "EARMARKED"), unit_ids=[unit_id] if unit_id else None,
         user_id=user_id, loan_id=loan.id, require_tagged=False,
         remarks=override_remark or f"Reserved to repay loan {loan.loan_no} ({loan.lender_project_code})")
    return em


def on_borrower_grn(grn, batches, user_id=None):
    from .returns import add_earmark_line
    made = []
    for batch in sorted((b for b in batches if b is not None), key=lambda b: b.id):
        rows = open_lines_for(grn.project_code, batch.asset_code)
        if not rows:
            continue
        b = grn.project_code
        individual = is_individual(batch.asset)
        free_units = []
        if individual:
            free_units = [u.id for u in AssetUnit.query.filter_by(
                batch_id=batch.id, owner_project_code=b, holder_project_code=b, bucket="AVAILABLE",
                is_active=True).order_by(AssetUnit.id).all()]
            free = Decimal(len(free_units))
        else:
            from app.models.assetMgmt import AssetPosition
            pos = AssetPosition.query.filter_by(batch_id=batch.id, owner_project_code=b, holder_project_code=b,
                                                bucket="AVAILABLE").first()
            free = d(pos.qty) if pos else Decimal(0)
        for ll, loan in rows:
            if free <= 0:
                break
            n = min(need(ll), free)
            if n <= 0:
                continue
            if individual:
                n = int(n)
                for uid_ in free_units[:n]:
                    made.append(_earmark(ll, loan, batch, Decimal(1), uid_, user_id, f"GRN {grn.grn_no}",
                                         batch.grn_item_id))
                    add_earmark_line(loan, made[-1], grn, user_id)
                free_units = free_units[n:]
                free -= n
            else:
                made.append(_earmark(ll, loan, batch, n, None, user_id, f"GRN {grn.grn_no}", batch.grn_item_id))
                add_earmark_line(loan, made[-1], grn, user_id)
                free -= n
    return made


def release(em, user_id=None, remark=None, override=False):
    if em.status != "ACTIVE":
        raise AssetError("This earmark is no longer active")
    ll = AssetLoanLine.query.get(em.loan_line_id)
    loan = AssetLoan.query.get(ll.loan_id)
    b = loan.borrower_project_code
    move(em.batch, em.qty, txn_type="EARMARK_RELEASE", ref_type="EARMARK", ref_id=em.id,
         src=Slot(b, b, "EARMARKED"), dst=slot(b), unit_ids=[em.unit_id] if em.unit_id else None,
         user_id=user_id, loan_id=loan.id, require_tagged=False, remarks=remark or "Earmark released")
    em.status, em.released_at = "RELEASED", datetime.utcnow()
    if override:
        em.is_override, em.override_remark = True, remark
    db.session.flush()


def earmarks_of_grn(grn_id):
    return (AssetEarmark.query.join(AssetBatch, AssetBatch.id == AssetEarmark.batch_id)
            .filter(AssetBatch.grn_id == grn_id, AssetBatch.is_reversed.is_(False),
                    AssetEarmark.status == "ACTIVE").all())


def grn_earmark_blockers(grn_id):
    out = []
    for em in earmarks_of_grn(grn_id):
        for line in AssetLoanReturnLine.query.filter_by(earmark_id=em.id).all():
            if line.ret.workflow_status not in ("Draft", "Reback", "Rejected", "Cancelled"):
                out.append(f"Loan Return {line.ret.return_no}")
    return list(dict.fromkeys(out))


def release_for_grn(grn, user_id=None, remarks=None):
    blockers = grn_earmark_blockers(grn.id)
    if blockers:
        raise AssetError("Assets of this GRN are on a submitted Loan Return: " + ", ".join(blockers)
                         + ". Send that return back first.", 409)
    for em in earmarks_of_grn(grn.id):
        for line in AssetLoanReturnLine.query.filter_by(earmark_id=em.id).all():
            ret = line.ret
            db.session.delete(line)
            db.session.flush()
            db.session.refresh(ret)
            if not ret.lines and ret.workflow_status in ("Draft", "Reback"):
                ret.workflow_status, ret.status = "Cancelled", "Inactive"
        release(em, user_id, remarks or f"GRN {grn.grn_no} undone")

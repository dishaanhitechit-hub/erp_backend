"""Loan Return (ASSET_MANAGEMENT_PLAN.md §4.3) — the borrower sends a loan back.

Approved on the BORROWER project's am_loan_return path. One return per loan.
Line modes:
  ORIGINAL    the borrowed quantity / tags go back (owner A, holder B → A/A in transit)
  EQUIVALENT  the borrower's own quantity of the same Asset Code goes instead
              (usually an earmark); at approval the borrowed quantity it keeps
              changes owner to the borrower (OWNERSHIP_SWAP, C3)
The lender's RETURN_IN receipt (loans.confirm_receipt) settles the loan.
"""
import uuid
from datetime import date, datetime
from decimal import Decimal

from app.extensions import db
from app.utils.batch_reads import read_ahead
from app.utils.pagination import paginate_query
from app.models.asset import Asset
from app.models.assetMgmt import (
    AssetBatch, AssetEarmark, AssetLedger, AssetLoan, AssetLoanLine, AssetLoanReturn, AssetLoanReturnLine,
    AssetPosition, AssetUnit,
)
from app.models.user import User
from app.response import res

from .common import LOCK_RETURN_NO, AssetError, d, f, iso, next_no, parse_date, parse_qty, ts
from .doc_flow import EDITABLE, Flow
from .loans import RETURNABLE, check_units, lock_line, lock_loan, refresh_status, returnable
from .positions import Slot, move, reverse_rows, slot
from .registration import is_individual
from . import item_loans

MODULE = "am_loan_return"


def _username(user_id):
    u = User.query.get(user_id) if user_id else None
    return u.username if u else None


def _get(ret_id, lock=False):
    q = AssetLoanReturn.query.filter_by(id=ret_id)
    if lock:
        q = q.populate_existing().with_for_update()
    ret = q.first()
    if not ret:
        raise AssetError("Loan return not found", 404)
    return ret


def _new(loan, user_id, return_date=None, remarks=None, source_grn_id=None):
    ret = AssetLoanReturn(
        return_no=next_no(AssetLoanReturn, "return_no", "LR-", LOCK_RETURN_NO, width=5),
        return_uuid=str(uuid.uuid4()), loan_id=loan.id,
        borrower_project_code=loan.borrower_project_code, lender_project_code=loan.lender_project_code,
        source_grn_id=source_grn_id, return_date=return_date or date.today(), remarks=remarks,
        workflow_status="Draft", current_level=0, locked=False, created_by=user_id,
        created_at=datetime.utcnow(), updated_at=datetime.utcnow(),
    )
    db.session.add(ret)
    db.session.flush()
    return ret


def add_earmark_line(loan, em, grn, user_id):
    """Earmark from a borrower GRN → its loan's draft return (created if none)."""
    ret = (AssetLoanReturn.query.filter(AssetLoanReturn.loan_id == loan.id,
                                        AssetLoanReturn.workflow_status.in_(EDITABLE))
           .order_by(AssetLoanReturn.id).first())
    if ret is None:
        ret = _new(loan, user_id, remarks=f"Drafted from GRN {grn.grn_no}", source_grn_id=grn.id)
    db.session.add(AssetLoanReturnLine(return_id=ret.id, loan_line_id=em.loan_line_id, mode="EQUIVALENT",
                                       batch_id=em.batch_id, unit_id=em.unit_id, earmark_id=em.id, qty=em.qty))
    db.session.flush()
    return ret


# ── lines ───────────────────────────────────────────────────────────────────

def _bool(v):
    return v in (True, "true", "True", 1, "1")


def _apply_lines(ret, rows, user_id):
    from .earmarks import release
    loan = AssetLoan.query.get(ret.loan_id)
    b = loan.borrower_project_code
    before = {x.earmark_id for x in ret.lines if x.earmark_id}
    for x in list(ret.lines):
        db.session.delete(x)
    db.session.flush()
    used = set()
    for i, row in enumerate(rows, start=1):
        ll = AssetLoanLine.query.get(int(row.get("loanLineId") or 0))
        if not ll or ll.loan_id != loan.id:
            raise AssetError(f"Line {i}: not a line of loan {loan.loan_no}")
        if ll.is_item:
            # repaid in kind from B's stock: same item, any lot, at a location of B's
            db.session.add(AssetLoanReturnLine(
                return_id=ret.id, loan_line_id=ll.id, mode="ITEM", qty=parse_qty(row.get("qty"), f"Line {i} qty"),
                stock_location=row.get("stockLocation") or None, remarks=row.get("remarks")))
            continue
        mode = (row.get("mode") or "ORIGINAL").upper()
        if mode not in ("ORIGINAL", "EQUIVALENT"):
            raise AssetError(f"Line {i}: mode must be ORIGINAL or EQUIVALENT")
        asset = Asset.query.filter_by(asset_code=ll.asset_code).first()
        qty = parse_qty(row.get("qty") or (1 if ll.unit_id else None), f"Line {i} qty")
        if is_individual(asset) and qty != 1:
            raise AssetError(f"Line {i}: a tagged unit is returned one per line")
        line = AssetLoanReturnLine(return_id=ret.id, loan_line_id=ll.id, mode=mode, qty=qty,
                                   remarks=row.get("remarks"))
        if mode == "ORIGINAL":
            line.batch_id, line.unit_id = ll.batch_id, ll.unit_id
            line.damaged = _bool(row.get("damaged"))
        else:
            em_id = int(row["earmarkId"]) if row.get("earmarkId") else None
            if em_id:
                em = AssetEarmark.query.get(em_id)
                if not em or em.status != "ACTIVE" or em.loan_line_id != ll.id:
                    raise AssetError(f"Line {i}: the earmark is not active for this loan line")
                if d(em.qty) != qty:
                    raise AssetError(f"Line {i}: an earmarked line returns the earmarked quantity ({d(em.qty):g})")
                line.batch_id, line.unit_id, line.earmark_id = em.batch_id, em.unit_id, em.id
                used.add(em.id)
            else:
                batch = AssetBatch.query.get(int(row.get("batchId") or 0))
                if not batch or batch.asset_code != ll.asset_code or batch.is_reversed:
                    raise AssetError(f"Line {i}: pick a batch of {ll.asset_code} owned by {b}")
                line.batch_id = batch.id
                if is_individual(asset):
                    uid_ = int(row.get("unitId") or 0)
                    check_units(asset, [uid_], slot(b), batch.id, require_tagged=False)
                    line.unit_id = uid_
        db.session.add(line)
    db.session.flush()
    for em_id in sorted(before - used):
        em = AssetEarmark.query.get(em_id)
        if em and em.status == "ACTIVE":
            release(em, user_id, f"Not used by return {ret.return_no}")
    db.session.refresh(ret)
    if not ret.lines:
        raise AssetError("Add at least one line")


def _check(ret):
    """Submit and final approval: quantities still fit (re-checked under locks)."""
    loan = AssetLoan.query.get(ret.loan_id)
    if loan.status not in RETURNABLE:
        raise AssetError(f"Loan {loan.loan_no} is {loan.status.lower().replace('_', ' ')} — nothing to return")
    per_line, units = {}, set()
    for x in ret.lines:
        per_line[x.loan_line_id] = per_line.get(x.loan_line_id, Decimal(0)) + d(x.qty)
        if x.unit_id:
            if x.unit_id in units:
                raise AssetError("The same unit is on two lines")
            units.add(x.unit_id)
        if x.earmark_id and x.earmark.status != "ACTIVE":
            raise AssetError("An earmark of this return was released — edit the return")
    for ll_id, q in per_line.items():
        ll = AssetLoanLine.query.get(ll_id)
        can = returnable(ll, exclude_return_id=ret.id)
        if q > can:
            raise AssetError(f"{ll.asset_code or ll.item_code}: only {can:g} still to return on this loan line; "
                             f"return has {q:g}")
    # item lines: B must hold the quantity at the chosen location
    need = {}
    for x in ret.lines:
        if x.mode == "ITEM":
            k = (x.loan_line.item_id, x.stock_location)
            need[k] = (x.loan_line, need.get(k, (None, Decimal(0)))[1] + d(x.qty))
    for (_, loc), (ll, q) in need.items():
        item_loans.need_stock(ll, loan.borrower_project_code, loc, q, "this return")


def _held(batch_id, owner, holder, bucket):
    pos = AssetPosition.query.filter_by(batch_id=batch_id, owner_project_code=owner, holder_project_code=holder,
                                        bucket=bucket).first()
    return d(pos.qty) if pos else Decimal(0)


def _on_final(ret, user_id):
    loan = lock_loan(ret.loan_id)
    a, b = loan.lender_project_code, loan.borrower_project_code
    transit = Slot(a, a, "IN_TRANSIT")
    common = dict(ref_type="LOAN_RETURN", ref_id=ret.id, ref_no=ret.return_no, txn_date=ret.return_date,
                  user_id=user_id, approved_by=user_id, loan_id=loan.id)
    items = False
    for x in sorted(ret.lines, key=lambda x: x.id):
        ll = lock_line(x.loan_line_id)
        units = [x.unit_id] if x.unit_id else None
        if x.mode == "ITEM":
            # out of B's stock now; into A's when A confirms (RETURN_IN)
            item_loans.need_stock(ll, b, x.stock_location, d(x.qty), f"return {ret.return_no}")
            item_loans.stock_move(item_loans.RETURN_SRC, ret.id, x.id, ret.return_date, ll, b,
                                  x.stock_location, -d(x.qty), user_id)
            items = True
            continue
        if x.mode == "ORIGINAL":
            move(ll.batch, x.qty, txn_type="RETURN_ISSUE", ref_line_id=x.id,
                 src=Slot(a, b, "DAMAGED" if x.damaged else "AVAILABLE"), dst=transit, unit_ids=units,
                 require_tagged=False, remarks=f"Back to {a}", **common)
            continue
        src = Slot(b, b, "EARMARKED") if x.earmark_id else slot(b)
        move(x.batch, x.qty, txn_type="RETURN_ISSUE", ref_line_id=x.id, src=src, dst=transit, unit_ids=units,
             require_tagged=False, remarks=f"Equivalent return to {a}", **common)
        if x.earmark_id:
            x.earmark.status = "CONSUMED"
        # the borrowed quantity this replaces stays with B and becomes B's (C3)
        left = d(x.qty)
        if ll.unit_id:
            u = AssetUnit.query.get(ll.unit_id)
            if u and u.is_active and u.owner_project_code == a and u.holder_project_code == b:
                move(ll.batch, 1, txn_type="OWNERSHIP_SWAP", ref_line_id=x.id, src=Slot(a, b, u.bucket),
                     dst=Slot(b, b, u.bucket), unit_ids=[u.id], require_tagged=False,
                     remarks=f"Now owned by {b} (equivalent returned)", **common)
            continue
        for bucket, txn in (("AVAILABLE", "OWNERSHIP_SWAP"), ("DAMAGED", "OWNERSHIP_SWAP_DAMAGED")):
            take = min(left, _held(ll.batch_id, a, b, bucket))
            if take > 0:
                move(ll.batch, take, txn_type=txn, ref_line_id=x.id, src=Slot(a, b, bucket),
                     dst=Slot(b, b, bucket), remarks=f"Now owned by {b} (equivalent returned)", **common)
                left -= take
    if items:
        from app.modules.finance.accounting.posting_engine import PostingError
        db.session.flush()
        try:
            item_loans.post(item_loans.RETURN_SRC, ret.id, user_id)
        except PostingError as e:
            raise AssetError(f"Accounting: {e}", 409)
    refresh_status(loan)


def _on_reject(ret, user_id):
    from .earmarks import release
    for x in ret.lines:
        if x.earmark_id and x.earmark.status == "ACTIVE":
            release(x.earmark, user_id, f"Return {ret.return_no} rejected")


flow = Flow(MODULE, lambda r: r.borrower_project_code, _on_final, check=_check, label="Loan Return")


# ── document ────────────────────────────────────────────────────────────────

def create(data, user_id):
    project = (data.get("projectCode") or "").strip()
    loan = lock_loan(int(data.get("loanId") or 0))
    if loan.borrower_project_code != project:
        raise AssetError(f"Loan {loan.loan_no} was not borrowed by {project}", 403)
    if loan.status not in RETURNABLE:
        raise AssetError(f"Loan {loan.loan_no} is {loan.status.lower().replace('_', ' ')} — nothing to return")
    ret = _new(loan, user_id, parse_date(data.get("returnDate"), "returnDate"), data.get("remarks"))
    _apply_lines(ret, data.get("lines") or [], user_id)
    db.session.commit()
    return res("Loan return created", {"id": ret.id, "returnNo": ret.return_no, "uuid": ret.return_uuid}, 201)


def edit(ret_id, data, user_id):
    ret = _get(ret_id, lock=True)
    if ret.workflow_status not in EDITABLE:
        raise AssetError("Only a Draft or sent-back return can be edited")
    if data.get("returnDate"):
        ret.return_date = parse_date(data.get("returnDate"), "returnDate")
    if "remarks" in data:
        ret.remarks = data.get("remarks")
    if "lines" in data:
        _apply_lines(ret, data.get("lines") or [], user_id)
    ret.updated_by, ret.updated_at = user_id, datetime.utcnow()
    if ret.workflow_status == "Reback":
        ret.correction_sent_at = None
    db.session.commit()
    return res("Loan return updated", {"id": ret.id}, 200)


def delete(ret_id, user_id):
    ret = _get(ret_id, lock=True)
    if ret.workflow_status not in EDITABLE:
        raise AssetError("Only a Draft or sent-back return can be deleted")
    _on_reject(ret, user_id)
    ret.workflow_status, ret.status = "Cancelled", "Inactive"
    ret.updated_by = user_id
    db.session.commit()
    return res("Loan return cancelled", {"id": ret.id}, 200)


def release_earmark(ret_id, data, user_id):
    """Override (§4.3): free an earmark of this return; remark required."""
    from .earmarks import release
    ret = _get(ret_id, lock=True)
    if ret.workflow_status not in EDITABLE:
        raise AssetError("Earmarks can be changed only while the return is Draft or sent back")
    remark = (data.get("remark") or "").strip()
    if not remark:
        raise AssetError("Remark required to change an earmark")
    em_id = int(data.get("earmarkId") or 0)
    line = next((x for x in ret.lines if x.earmark_id == em_id), None)
    if not line:
        raise AssetError("This earmark is not on the return")
    em = line.earmark
    db.session.delete(line)
    db.session.flush()
    release(em, user_id, remark, override=True)
    db.session.refresh(ret)
    db.session.commit()
    return res("Earmark released", {"id": ret.id, "lineCount": len(ret.lines)}, 200)


def suggest(args):
    """Lines a new return can carry: every loan line with quantity to return."""
    loan = AssetLoan.query.get(int(args.get("loanId") or 0))
    if not loan:
        raise AssetError("Loan not found", 404)
    from .earmarks import active_earmarked
    out = []
    for ll in loan.lines:
        can = returnable(ll)
        if can <= 0:
            continue
        b, a = loan.borrower_project_code, loan.lender_project_code
        if ll.is_item:
            out.append({
                "loanLineId": ll.id, "isItem": True, "itemId": ll.item_id, "itemCode": ll.item_code,
                "itemName": ll.item.item_name if ll.item else None,
                "unit": ll.item.unit.unit_name if ll.item and ll.item.unit else None,
                "returnable": f(can), "rate": f(ll.rate),
                "stockAtBorrower": f(item_loans.balance(ll.item_id, b, None)),
                "locations": item_loans.locations(ll.item_id, b),
            })
            continue
        out.append({
            "loanLineId": ll.id, "assetCode": ll.asset_code,
            "assetName": ll.batch.asset.asset_name if ll.batch and ll.batch.asset else None,
            "trackingMode": ll.batch.asset.tracking_mode if ll.batch and ll.batch.asset else None,
            "batchId": ll.batch_id, "batchNo": ll.batch.batch_no if ll.batch else None,
            "unitId": ll.unit_id, "unitTag": ll.unit.unit_tag if ll.unit else None,
            "returnable": f(can), "earmarked": f(active_earmarked(ll.id)),
            "heldAvailable": f(_held(ll.batch_id, a, b, "AVAILABLE")),
            "heldDamaged": f(_held(ll.batch_id, a, b, "DAMAGED")),
            "earmarks": [{"id": e.id, "qty": f(e.qty), "batchId": e.batch_id, "batchNo": e.batch.batch_no,
                          "unitId": e.unit_id, "unitTag": e.unit.unit_tag if e.unit_id and e.unit else None}
                         for e in AssetEarmark.query.filter_by(loan_line_id=ll.id, status="ACTIVE").all()],
        })
    return res("Returnable lines", out, 200)


# workflow/unapprove.py hook (reback after approval): only before the lender confirmed anything
def return_blocker_strings(record):
    if any(d(x.qty_received) > 0 for x in record.lines):
        return [f"Asset Receipt at {record.lender_project_code}"]
    return []


def undo_return(record, user_id=None, remarks=None):
    if return_blocker_strings(record):
        raise AssetError(f"{record.lender_project_code} has confirmed receipt of this return — it cannot be undone", 409)
    loan = lock_loan(record.loan_id)
    rows = AssetLedger.query.filter_by(ref_type="LOAN_RETURN", ref_id=record.id,
                                       is_reversal=False, is_reversed=False).all()
    reverse_rows(rows, user_id, remarks or f"{record.return_no} undone")
    for x in record.lines:
        if x.earmark_id and x.earmark.status == "CONSUMED":
            x.earmark.status = "ACTIVE"
    refresh_status(loan)


# ── read ────────────────────────────────────────────────────────────────────

def out(ret, full=True):
    loan = ret.loan
    o = {
        "id": ret.id, "uuid": ret.return_uuid, "returnNo": ret.return_no, "loanId": ret.loan_id,
        "loanNo": loan.loan_no if loan else None, "loanStatus": loan.status if loan else None,
        "projectCode": ret.borrower_project_code, "borrowerProjectCode": ret.borrower_project_code,
        "lenderProjectCode": ret.lender_project_code, "sourceGrnId": ret.source_grn_id,
        "returnDate": iso(ret.return_date), "remarks": ret.remarks,
        "workflowStatus": ret.workflow_status, "status": ret.status, "currentLevel": ret.current_level,
        "locked": bool(ret.locked), "createdBy": _username(ret.created_by),
        "createdTs": ret.created_at.isoformat() + "Z" if ret.created_at else None,
        "submittedAt": ts(ret.submitted_at), "finalApprovedAt": ts(ret.final_approved_at),
        "lineCount": len(ret.lines), "totalQty": f(sum((d(x.qty) for x in ret.lines), Decimal(0))),
        "receivedQty": f(sum((d(x.qty_received) for x in ret.lines), Decimal(0))),
    }
    if full:
        o["lines"] = [{
            "id": x.id, "loanLineId": x.loan_line_id, "mode": x.mode, "qty": f(x.qty),
            "qtyReceived": f(x.qty_received), "damaged": bool(x.damaged), "remarks": x.remarks,
            "isItem": x.mode == "ITEM", "stockLocation": x.stock_location,
            "itemCode": x.loan_line.item_code if x.loan_line else None,
            "itemName": x.loan_line.item.item_name if x.loan_line and x.loan_line.item else None,
            "assetCode": x.batch.asset_code if x.batch else None,
            "assetName": x.batch.asset.asset_name if x.batch and x.batch.asset else None,
            "batchId": x.batch_id, "batchNo": x.batch.batch_no if x.batch else None,
            "unitId": x.unit_id, "unitTag": x.unit.unit_tag if x.unit else None,
            "earmarkId": x.earmark_id,
            "loanBatchNo": x.loan_line.batch.batch_no if x.loan_line and x.loan_line.batch else None,
            "loanUnitTag": x.loan_line.unit.unit_tag if x.loan_line and x.loan_line.unit else None,
        } for x in ret.lines]
    return o


def get(ret_id):
    return res("Loan return", out(_get(ret_id)), 200)


def get_by_uuid(u):
    ret = AssetLoanReturn.query.filter_by(return_uuid=u).first()
    if not ret:
        raise AssetError("Loan return not found", 404)
    return res("Loan return", out(ret), 200)


def list_(args):
    q = AssetLoanReturn.query
    p = args.get("projectCode")
    if p:
        q = q.filter(db.or_(AssetLoanReturn.borrower_project_code == p, AssetLoanReturn.lender_project_code == p))
    if args.get("loanId"):
        q = q.filter(AssetLoanReturn.loan_id == int(args["loanId"]))
    if args.get("status"):
        q = q.filter(AssetLoanReturn.workflow_status.in_(args["status"].split(",")))
    rows = paginate_query(q.order_by(AssetLoanReturn.id.desc()))[0]
    read_ahead(User, [r.created_by for r in rows])
    return res("Loan returns", [out(r, full=False) for r in rows], 200)

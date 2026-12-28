"""Loan Incident (D1, ASSET_MANAGEMENT_PLAN.md §4.4) — borrowed assets damaged or lost.

Raised by the borrower, approved on the LENDER project's am_loan_incident path.
  DAMAGED + RETURN_DAMAGED  A/B AVAILABLE → A/B DAMAGED (still owed; returned as damaged)
  LOST    + WRITE_OFF       out of the register (WRITE_OFF), qty_lost += n — loan owes less;
                            the ledger names the borrower as responsible
  LOST    + REPLACE         out of the register (INCIDENT_LOST), still owed — the borrower
                            repays with an equivalent (its next GRN earmarks it)
Write-off accounting waits for the Phase 3 disposal posting (§13.8).
"""
import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy.orm import selectinload

from app.extensions import db
from app.utils.pagination import paginate_query
from app.models.assetMgmt import (
    AssetBatch, AssetLedger, AssetLoan, AssetLoanIncident, AssetLoanLine, AssetPosition, AssetUnit,
)
from app.models.user import User
from app.response import res

from .common import LOCK_INCIDENT_NO, AssetError, d, f, iso, next_no, parse_date, parse_qty, ts, usernames
from .doc_flow import EDITABLE, Flow
from .loans import lock_line, lock_loan, refresh_status, returnable
from .positions import Slot, move, reverse_rows

MODULE = "am_loan_incident"
RESOLUTIONS = {"DAMAGED": ("RETURN_DAMAGED",), "LOST": ("WRITE_OFF", "REPLACE")}


def _get(inc_id, lock=False):
    q = AssetLoanIncident.query.filter_by(id=inc_id)
    if lock:
        q = q.populate_existing().with_for_update()
    inc = q.first()
    if not inc:
        raise AssetError("Loan incident not found", 404)
    return inc


def _held(ll, bucket):
    if ll.unit_id:
        u = AssetUnit.query.get(ll.unit_id)
        ok = u and u.is_active and (u.owner_project_code, u.bucket) == (ll.loan.lender_project_code, bucket) \
            and u.holder_project_code == ll.loan.borrower_project_code
        return Decimal(1) if ok else Decimal(0)
    pos = AssetPosition.query.filter_by(batch_id=ll.batch_id, owner_project_code=ll.loan.lender_project_code,
                                        holder_project_code=ll.loan.borrower_project_code, bucket=bucket).first()
    return d(pos.qty) if pos else Decimal(0)


def _apply(inc, data):
    kind = (data.get("kind") or inc.kind or "").upper()
    if kind not in RESOLUTIONS:
        raise AssetError("kind must be DAMAGED or LOST")
    resolution = (data.get("resolution") or (RESOLUTIONS[kind][0] if kind == "DAMAGED" else "")).upper()
    if resolution not in RESOLUTIONS[kind]:
        raise AssetError(f"{kind} needs resolution {' or '.join(RESOLUTIONS[kind])}")
    ll = AssetLoanLine.query.get(int(data.get("loanLineId") or inc.loan_line_id or 0))
    if not ll or ll.loan_id != inc.loan_id:
        raise AssetError("Pick a line of this loan")
    if ll.is_item:
        raise AssetError(f"{ll.item_code} is an item loan — it is repaid in kind with a Loan Return "
                         f"(damaged or used up material is replaced from new stock)")
    qty = Decimal(1) if ll.unit_id else parse_qty(data.get("qty"), "qty")
    remarks = (data.get("remarks") or "").strip()
    if not remarks:
        raise AssetError("Describe what happened (remarks)")
    inc.kind, inc.resolution, inc.loan_line_id, inc.unit_id, inc.qty = kind, resolution, ll.id, ll.unit_id, qty
    inc.incident_date = parse_date(data.get("incidentDate"), "incidentDate") or inc.incident_date or date.today()
    inc.remarks = remarks


def _check(inc):
    ll = AssetLoanLine.query.get(inc.loan_line_id)
    loan = ll.loan
    if loan.status not in ("OPEN", "PARTIALLY_RETURNED"):
        raise AssetError(f"Loan {loan.loan_no} is {loan.status.lower().replace('_', ' ')}")
    held = _held(ll, "AVAILABLE") + (_held(ll, "DAMAGED") if inc.kind == "LOST" else 0)
    can = min(held, returnable(ll))
    if d(inc.qty) > can:
        raise AssetError(f"{ll.asset_code}: only {can:g} of this loan line is with {loan.borrower_project_code}"
                         f"{' and free' if inc.kind == 'DAMAGED' else ''}")


def _on_final(inc, user_id):
    loan = lock_loan(inc.loan_id)
    ll = lock_line(inc.loan_line_id)
    a, b = loan.lender_project_code, loan.borrower_project_code
    common = dict(ref_type="LOAN_INCIDENT", ref_id=inc.id, ref_no=inc.incident_no, txn_date=inc.incident_date,
                  user_id=user_id, approved_by=user_id, loan_id=loan.id, require_tagged=False)
    units = [ll.unit_id] if ll.unit_id else None
    if inc.kind == "DAMAGED":
        move(ll.batch, inc.qty, txn_type="INCIDENT_DAMAGED", ref_line_id=1, src=Slot(a, b, "AVAILABLE"),
             dst=Slot(a, b, "DAMAGED"), unit_ids=units, remarks=f"Damaged at {b}: {inc.remarks}", **common)
    else:
        txn = "WRITE_OFF" if inc.resolution == "WRITE_OFF" else "INCIDENT_LOST"
        note = (f"Lost at {b} — responsible: {b}" + ("" if txn == "WRITE_OFF" else " (to be replaced)")
                + f". {inc.remarks}")
        left = d(inc.qty)
        for n, bucket in ((1, "AVAILABLE"), (2, "DAMAGED")):
            take = min(left, _held(ll, bucket))
            if take > 0:
                move(ll.batch, take, txn_type=txn, ref_line_id=n, src=Slot(a, b, bucket), dst=None,
                     unit_ids=units, remarks=note, **common)
                left -= take
        if left > 0:
            raise AssetError(f"Only {d(inc.qty) - left:g} of this loan line is still with {b}", 409)
        if txn == "WRITE_OFF":
            ll.qty_lost = d(ll.qty_lost) + d(inc.qty)
            # the lender books the loss: a Draft disposal (accounting only) for its approvers
            from .disposals import draft_from_incident
            draft_from_incident(inc, user_id)
    refresh_status(loan)


flow = Flow(MODULE, lambda i: i.lender_project_code, _on_final, check=_check, label="Loan Incident")


def create(data, user_id):
    project = (data.get("projectCode") or "").strip()
    loan = AssetLoan.query.get(int(data.get("loanId") or 0))
    if not loan:
        raise AssetError("Loan not found", 404)
    if loan.borrower_project_code != project:
        raise AssetError(f"Incidents are raised by the borrowing project ({loan.borrower_project_code})", 403)
    inc = AssetLoanIncident(
        incident_no=next_no(AssetLoanIncident, "incident_no", "LI-", LOCK_INCIDENT_NO, width=5),
        incident_uuid=str(uuid.uuid4()), loan_id=loan.id,
        borrower_project_code=loan.borrower_project_code, lender_project_code=loan.lender_project_code,
        workflow_status="Draft", current_level=0, locked=False, created_by=user_id,
        created_at=datetime.utcnow(), updated_at=datetime.utcnow(),
    )
    _apply(inc, data)
    db.session.add(inc)
    db.session.flush()
    _check(inc)
    db.session.commit()
    return res("Loan incident created", {"id": inc.id, "incidentNo": inc.incident_no,
                                         "uuid": inc.incident_uuid}, 201)


def edit(inc_id, data, user_id):
    inc = _get(inc_id, lock=True)
    if inc.workflow_status not in EDITABLE:
        raise AssetError("Only a Draft or sent-back incident can be edited")
    _apply(inc, data)
    _check(inc)
    inc.updated_by, inc.updated_at = user_id, datetime.utcnow()
    db.session.commit()
    return res("Loan incident updated", {"id": inc.id}, 200)


def delete(inc_id, user_id):
    inc = _get(inc_id, lock=True)
    if inc.workflow_status not in EDITABLE:
        raise AssetError("Only a Draft or sent-back incident can be deleted")
    inc.workflow_status, inc.status, inc.updated_by = "Cancelled", "Inactive", user_id
    db.session.commit()
    return res("Loan incident cancelled", {"id": inc.id}, 200)


def incident_blocker_strings(record):
    return []


def undo_incident(record, user_id=None, remarks=None):
    loan = lock_loan(record.loan_id)
    rows = AssetLedger.query.filter_by(ref_type="LOAN_INCIDENT", ref_id=record.id,
                                       is_reversal=False, is_reversed=False).all()
    reverse_rows(rows, user_id, remarks or f"{record.incident_no} undone")
    if record.kind == "LOST" and record.resolution == "WRITE_OFF":
        from .disposals import cancel_incident_draft, incident_blocker
        why = incident_blocker(record)
        if why:
            raise AssetError(why, 409)
        cancel_incident_draft(record, user_id)
        ll = lock_line(record.loan_line_id)
        ll.qty_lost = d(ll.qty_lost) - d(record.qty)
    refresh_status(loan)


def _username(user_id):
    u = User.query.get(user_id) if user_id else None
    return u.username if u else None


def out(inc, names=None):
    """names: {user id: username} when a list has read them already."""
    ll = inc.loan_line
    return {
        "id": inc.id, "uuid": inc.incident_uuid, "incidentNo": inc.incident_no, "loanId": inc.loan_id,
        "loanNo": inc.loan.loan_no if inc.loan else None, "loanLineId": inc.loan_line_id,
        "projectCode": inc.borrower_project_code, "borrowerProjectCode": inc.borrower_project_code,
        "lenderProjectCode": inc.lender_project_code, "kind": inc.kind, "resolution": inc.resolution,
        "qty": f(inc.qty), "incidentDate": iso(inc.incident_date), "remarks": inc.remarks,
        "assetCode": ll.asset_code if ll else None,
        "assetName": ll.batch.asset.asset_name if ll and ll.batch and ll.batch.asset else None,
        "batchNo": ll.batch.batch_no if ll and ll.batch else None,
        "unitId": inc.unit_id, "unitTag": inc.unit.unit_tag if inc.unit else None,
        "workflowStatus": inc.workflow_status, "status": inc.status, "currentLevel": inc.current_level,
        "locked": bool(inc.locked), "createdBy": _username(inc.created_by) if names is None else names.get(inc.created_by),
        "createdTs": inc.created_at.isoformat() + "Z" if inc.created_at else None,
        "submittedAt": ts(inc.submitted_at), "finalApprovedAt": ts(inc.final_approved_at),
    }


def get(inc_id):
    return res("Loan incident", out(_get(inc_id)), 200)


def get_by_uuid(u):
    inc = AssetLoanIncident.query.filter_by(incident_uuid=u).first()
    if not inc:
        raise AssetError("Loan incident not found", 404)
    return res("Loan incident", out(inc), 200)


def list_(args):
    q = AssetLoanIncident.query
    p = args.get("projectCode")
    if p:
        q = q.filter(db.or_(AssetLoanIncident.borrower_project_code == p, AssetLoanIncident.lender_project_code == p))
    if args.get("loanId"):
        q = q.filter(AssetLoanIncident.loan_id == int(args["loanId"]))
    if args.get("status"):
        q = q.filter(AssetLoanIncident.workflow_status.in_(args["status"].split(",")))
    line = selectinload(AssetLoanIncident.loan_line)
    rows = (paginate_query(q.options(selectinload(AssetLoanIncident.loan), selectinload(AssetLoanIncident.unit),
                      line.selectinload(AssetLoanLine.batch).selectinload(AssetBatch.asset))
            .order_by(AssetLoanIncident.id.desc()))[0])
    names = usernames(r.created_by for r in rows)
    return res("Loan incidents", [out(r, names) for r in rows], 200)

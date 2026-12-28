"""Maintenance & repair — P3, ASSET_MANAGEMENT_PLAN.md §11 "P3 design" Q3.

One record = one batch quantity or one tagged unit held at the project.
  open    AVAILABLE / DAMAGED → MAINTENANCE   (MAINTENANCE_IN,  ref line 1)
  close   MAINTENANCE → AVAILABLE (repaired) or DAMAGED (beyond repair)
                                              (MAINTENANCE_OUT, ref line 2)
  reopen  reverses the close; cancel reverses the open (while not closed).
No approval and no accounting: cost is for information; the vendor's PO /
SRN / bill posts the expense.
"""
from datetime import date, datetime

from app.extensions import db
from app.utils.pagination import paginate_query
from app.models.assetMgmt import AssetLedger, AssetMaintenance
from app.response import res

from .common import LOCK_MAINT_NO, AssetError, asset_names, d, f, iso, next_no, parse_date, parse_money, parse_qty, ts
from .held import allocate_held, get_asset
from .positions import Slot, move, reverse_rows

TYPES = ("PREVENTIVE", "BREAKDOWN")
OUTCOMES = ("REPAIRED", "BEYOND_REPAIR")


def _get(mid, lock=False):
    q = AssetMaintenance.query.filter_by(id=mid)
    if lock:
        q = q.populate_existing().with_for_update()
    m = q.first()
    if not m:
        raise AssetError("Maintenance record not found", 404)
    return m


def _same_project(m, data):
    p = (data.get("projectCode") or "").strip()
    if p and p != m.project_code:
        raise AssetError(f"This record belongs to {m.project_code}", 403)


def _hours(val):
    v = parse_money(val, "downtimeHours")
    return v


def _info(m, data):
    """Fields that may be corrected at any time (no quantity effect)."""
    if "maintType" in data:
        t = (data.get("maintType") or "").upper()
        if t not in TYPES:
            raise AssetError("maintType must be PREVENTIVE or BREAKDOWN")
        m.maint_type = t
    if "doneBy" in data:
        by = (data.get("doneBy") or "IN_HOUSE").upper()
        if by not in ("IN_HOUSE", "VENDOR"):
            raise AssetError("doneBy must be IN_HOUSE or VENDOR")
        m.done_by = by
    for key, col, n in (("vendorName", "vendor_name", 200), ("orderRef", "order_ref", 100)):
        if key in data:
            setattr(m, col, (data.get(key) or "").strip()[:n] or None)
    for key, col in (("problem", "problem"), ("workDone", "work_done")):
        if key in data:
            setattr(m, col, data.get(key) or None)
    if "cost" in data:
        m.cost = parse_money(data.get("cost"), "cost")
    if "downtimeHours" in data:
        m.downtime_hours = _hours(data.get("downtimeHours"))
    if "nextServiceDue" in data:
        m.next_service_due = parse_date(data.get("nextServiceDue"), "nextServiceDue")
    if m.done_by == "VENDOR" and not m.vendor_name:
        raise AssetError("Name the vendor doing the repair")


def open_(data, user_id):
    project = (data.get("projectCode") or "").strip()
    if not project:
        raise AssetError("projectCode required")
    asset = get_asset(data.get("assetCode"))
    src_bucket = (data.get("fromBucket") or "AVAILABLE").upper()
    if src_bucket not in ("AVAILABLE", "DAMAGED"):
        raise AssetError("fromBucket must be AVAILABLE or DAMAGED")
    unit_ids = [int(data["unitId"])] if data.get("unitId") else []
    qty = d(1) if unit_ids else parse_qty(data.get("qty"), "qty")
    picks = allocate_held(asset, project, qty, src_bucket, data.get("batchId"), unit_ids)
    if len(picks) > 1:
        raise AssetError("That quantity spans several batches — pick one batch (one record per batch)")
    batch, owner, qty, units = picks[0]
    start = parse_date(data.get("startDate"), "startDate") or date.today()
    m = AssetMaintenance(
        maint_no=next_no(AssetMaintenance, "maint_no", "MR-", LOCK_MAINT_NO, width=5),
        project_code=project, asset_code=asset.asset_code, batch_id=batch.id, unit_id=units[0] if units else None,
        owner_project_code=owner, qty=qty, from_bucket=src_bucket, maint_type="BREAKDOWN", done_by="IN_HOUSE",
        start_date=start, status="OPEN", created_by=user_id,
    )
    _info(m, {"maintType": data.get("maintType") or "BREAKDOWN", **{k: v for k, v in data.items()
                                                                     if k != "maintType"}})
    db.session.add(m)
    db.session.flush()
    move(batch, qty, txn_type="MAINTENANCE_IN", ref_type="MAINTENANCE", ref_id=m.id, ref_line_id=1,
         ref_no=m.maint_no, src=Slot(owner, project, src_bucket), dst=Slot(owner, project, "MAINTENANCE"),
         unit_ids=units, txn_date=start, user_id=user_id,
         remarks=(f"{m.maint_type.title()} maintenance" + (f" by {m.vendor_name}" if m.vendor_name else "")
                  + (f": {m.problem}" if m.problem else ""))[:1000])
    db.session.commit()
    return res("Sent to maintenance", {"id": m.id, "maintNo": m.maint_no}, 201)


def edit(mid, data, user_id):
    m = _get(mid, lock=True)
    _same_project(m, data)
    if m.status == "CANCELLED":
        raise AssetError("Cancelled record")
    _info(m, data)
    db.session.commit()
    return res("Saved", {"id": m.id}, 200)


def close(mid, data, user_id):
    m = _get(mid, lock=True)
    _same_project(m, data)
    if m.status != "OPEN":
        raise AssetError(f"{m.maint_no} is {m.status.lower()}")
    outcome = (data.get("outcome") or "REPAIRED").upper()
    if outcome not in OUTCOMES:
        raise AssetError("outcome must be REPAIRED or BEYOND_REPAIR")
    end = parse_date(data.get("endDate"), "endDate") or date.today()
    if end < m.start_date:
        raise AssetError("End date cannot be before the start date")
    _info(m, data)
    if m.downtime_hours is None:
        m.downtime_hours = d((end - m.start_date).days * 24)
    dst = "AVAILABLE" if outcome == "REPAIRED" else "DAMAGED"
    move(m.batch, m.qty, txn_type="MAINTENANCE_OUT", ref_type="MAINTENANCE", ref_id=m.id, ref_line_id=2,
         ref_no=m.maint_no, src=Slot(m.owner_project_code, m.project_code, "MAINTENANCE"),
         dst=Slot(m.owner_project_code, m.project_code, dst), unit_ids=[m.unit_id] if m.unit_id else None,
         txn_date=end, user_id=user_id,
         remarks=("Repaired" if outcome == "REPAIRED" else "Beyond repair")
         + (f": {m.work_done}" if m.work_done else ""))
    m.status, m.end_date, m.outcome, m.closed_by, m.closed_at = "CLOSED", end, outcome, user_id, datetime.utcnow()
    db.session.commit()
    return res("Maintenance closed", {"id": m.id, "status": m.status}, 200)


def _active(m, line):
    return AssetLedger.query.filter_by(ref_type="MAINTENANCE", ref_id=m.id, ref_line_id=line,
                                       is_reversal=False, is_reversed=False).all()


def reopen(mid, data, user_id):
    m = _get(mid, lock=True)
    _same_project(m, data)
    remark = (data.get("remark") or "").strip()
    if not remark:
        raise AssetError("Remark required")
    if m.status != "CLOSED":
        raise AssetError("Only a closed record can be reopened")
    reverse_rows(_active(m, 2), user_id, remark)
    m.status, m.end_date, m.outcome, m.closed_by, m.closed_at = "OPEN", None, None, None, None
    db.session.commit()
    return res("Reopened", {"id": m.id, "status": m.status}, 200)


def cancel(mid, data, user_id):
    m = _get(mid, lock=True)
    _same_project(m, data)
    remark = (data.get("remark") or "").strip()
    if not remark:
        raise AssetError("Remark required")
    if m.status != "OPEN":
        raise AssetError("Only an open record can be cancelled (reopen it first)")
    reverse_rows(_active(m, 1), user_id, remark)
    m.status = "CANCELLED"
    m.work_done = ((m.work_done + "\n") if m.work_done else "") + f"Cancelled: {remark}"
    db.session.commit()
    return res("Cancelled", {"id": m.id, "status": m.status}, 200)


# ── read ─────────────────────────────────────────────────────────────────────

def out_many(records):
    names = asset_names(m.asset_code for m in records)
    return [out(m, names) for m in records]


def out(m, names=None):
    """names: {asset code: name} when out_many has read them."""
    names = asset_names([m.asset_code]) if names is None else names
    return {
        "id": m.id, "maintNo": m.maint_no, "projectCode": m.project_code, "assetCode": m.asset_code,
        "assetName": names.get(m.asset_code), "batchId": m.batch_id,
        "batchNo": m.batch.batch_no if m.batch else None, "unitId": m.unit_id,
        "unitTag": m.unit.unit_tag if m.unit else None, "ownerProjectCode": m.owner_project_code,
        "borrowed": m.owner_project_code != m.project_code, "qty": f(m.qty), "fromBucket": m.from_bucket,
        "maintType": m.maint_type, "doneBy": m.done_by, "vendorName": m.vendor_name, "orderRef": m.order_ref,
        "startDate": iso(m.start_date), "problem": m.problem, "status": m.status, "endDate": iso(m.end_date),
        "outcome": m.outcome, "workDone": m.work_done, "downtimeHours": f(m.downtime_hours), "cost": f(m.cost),
        "nextServiceDue": iso(m.next_service_due),
        "serviceDue": bool(m.next_service_due and m.next_service_due <= date.today() and m.status == "CLOSED"),
        "daysOpen": (date.today() - m.start_date).days if m.status == "OPEN" else None,
        "createdBy": m.creator.username if m.creator else None,
        "createdTs": m.created_at.isoformat() + "Z" if m.created_at else None, "closedAt": ts(m.closed_at),
    }


def get(mid):
    return res("Maintenance record", out(_get(mid)), 200)


def list_(args):
    q = AssetMaintenance.query
    if args.get("projectCode"):
        q = q.filter(AssetMaintenance.project_code == args["projectCode"])
    if args.get("status"):
        q = q.filter(AssetMaintenance.status.in_(args["status"].split(",")))
    if args.get("assetCode"):
        q = q.filter(AssetMaintenance.asset_code == args["assetCode"])
    if args.get("unitId"):
        q = q.filter(AssetMaintenance.unit_id == int(args["unitId"]))
    if args.get("batchId"):
        q = q.filter(AssetMaintenance.batch_id == int(args["batchId"]))
    return res("Maintenance", out_many(paginate_query(q.order_by(AssetMaintenance.id.desc()))[0]), 200)

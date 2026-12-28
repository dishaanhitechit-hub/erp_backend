"""Custody (issue / return) — P3, ASSET_MANAGEMENT_PLAN.md §11 "P3 design" Q1/Q2.

Assets held at a project (own or borrowed) are handed to a custodian:
  issue   AVAILABLE → IN_USE   (ASSIGN, ref CUSTODY / custody id / line id)
  return  IN_USE → AVAILABLE, or DAMAGED when returned damaged
          (ASSIGN_RETURN, ref CUSTODY_RETURN / return id / return line id)
No approval: it takes effect when saved. Mistakes are undone by reversal rows
(reverse a return, or cancel the slip once all its returns are reversed).
"""
from datetime import date, datetime
from decimal import Decimal

from app.extensions import db
from app.models.assetMgmt import (
    AssetCustody, AssetCustodyLine, AssetCustodyReturn, AssetCustodyReturnLine, AssetLedger, AssetUnit,
)
from app.models.employee import Employee
from app.response import res

from .common import LOCK_CUSTODY_NO, AssetError, asset_names, d, f, iso, next_no, parse_date, parse_qty, ts
from .held import allocate_held, get_asset
from .positions import Slot, move, reverse_rows

LIVE = ("OPEN", "PARTIALLY_RETURNED")


def _get(custody_id, lock=False):
    q = AssetCustody.query.filter_by(id=custody_id)
    if lock:
        q = q.populate_existing().with_for_update()
    c = q.first()
    if not c:
        raise AssetError("Custody slip not found", 404)
    return c


def _same_project(c, data):
    p = (data.get("projectCode") or "").strip()
    if p and p != c.project_code:
        raise AssetError(f"This custody slip belongs to {c.project_code}", 403)


def outstanding(line):
    return d(line.qty) - d(line.qty_returned)


def _refresh(c):
    if c.status == "CANCELLED":
        return
    total = sum((d(x.qty) for x in c.lines), Decimal(0))
    back = sum((d(x.qty_returned) for x in c.lines), Decimal(0))
    c.status = "CLOSED" if back >= total else ("PARTIALLY_RETURNED" if back > 0 else "OPEN")


def _set_custodian(unit_id, c):
    u = AssetUnit.query.get(unit_id)
    if not u:
        return
    if c is None:
        u.custodian_type = u.custodian_employee_id = u.custodian_name = None
    else:
        u.custodian_type, u.custodian_employee_id, u.custodian_name = c.custodian_type, c.employee_id, \
            c.custodian_name
        if c.location:
            u.location = c.location


def _custodian(data):
    kind = (data.get("custodianType") or "EMPLOYEE").upper()
    if kind == "EMPLOYEE":
        emp = Employee.query.get(int(data.get("employeeId") or 0))
        if not emp:
            raise AssetError("Pick the employee")
        if (emp.employee_status or "Active") == "Inactive":
            raise AssetError(f"{emp.full_name} is inactive")
        return kind, emp.id, emp.full_name
    if kind != "OTHER":
        raise AssetError("custodianType must be EMPLOYEE or OTHER")
    name = (data.get("custodianName") or "").strip()
    if not name:
        raise AssetError("Name the custodian (gang, sub-contractor, person)")
    return kind, None, name[:150]


def create(data, user_id):
    project = (data.get("projectCode") or "").strip()
    if not project:
        raise AssetError("projectCode required")
    issue_date = parse_date(data.get("issueDate"), "issueDate") or date.today()
    due = parse_date(data.get("expectedReturnDate"), "expectedReturnDate")
    if due and due < issue_date:
        raise AssetError("Expected return date cannot be before the issue date")
    kind, emp_id, name = _custodian(data)
    rows = [r for r in (data.get("lines") or []) if r.get("assetCode")]
    if not rows:
        raise AssetError("Add at least one asset")

    c = AssetCustody(
        custody_no=next_no(AssetCustody, "custody_no", "CU-", LOCK_CUSTODY_NO, width=5),
        project_code=project, issue_date=issue_date, custodian_type=kind, employee_id=emp_id,
        custodian_name=name, location=(data.get("location") or "").strip()[:150] or None,
        purpose=(data.get("purpose") or "").strip()[:500] or None, expected_return_date=due,
        status="OPEN", remarks=data.get("remarks"), created_by=user_id,
    )
    db.session.add(c)
    db.session.flush()

    for i, row in enumerate(rows, 1):
        asset = get_asset(row.get("assetCode"))
        unit_ids = row.get("unitIds") or []
        q = Decimal(len(unit_ids)) if unit_ids else parse_qty(row.get("qty"), f"Line {i} qty")
        for batch, owner, qty, units in allocate_held(asset, project, q, "AVAILABLE", row.get("batchId"),
                                                     unit_ids):
            for uid_ in (units or [None]):
                line = AssetCustodyLine(custody_id=c.id, asset_code=asset.asset_code, batch_id=batch.id,
                                        unit_id=uid_, owner_project_code=owner,
                                        qty=Decimal(1) if uid_ else qty)
                db.session.add(line)
                db.session.flush()
                move(batch, line.qty, txn_type="ASSIGN", ref_type="CUSTODY", ref_id=c.id, ref_line_id=line.id,
                     ref_no=c.custody_no, src=Slot(owner, project, "AVAILABLE"), dst=Slot(owner, project, "IN_USE"),
                     unit_ids=[uid_] if uid_ else None, txn_date=issue_date, user_id=user_id,
                     remarks=f"Issued to {name}" + (f" at {c.location}" if c.location else ""))
                if uid_:
                    _set_custodian(uid_, c)
    db.session.commit()
    return res("Issued", {"id": c.id, "custodyNo": c.custody_no}, 201)


def return_(custody_id, data, user_id):
    c = _get(custody_id, lock=True)
    _same_project(c, data)
    if c.status not in LIVE:
        raise AssetError(f"Custody slip {c.custody_no} is {c.status.lower().replace('_', ' ')}")
    rdate = parse_date(data.get("returnDate"), "returnDate") or date.today()
    if rdate < c.issue_date:
        raise AssetError("Return date cannot be before the issue date")
    by_id = {x.id: x for x in c.lines}
    rows = [r for r in (data.get("lines") or []) if r.get("lineId") and d(r.get("qty")) > 0]
    if not rows:
        raise AssetError("Enter what came back")
    ret = AssetCustodyReturn(custody_id=c.id, return_date=rdate, remarks=data.get("remarks"), created_by=user_id)
    db.session.add(ret)
    db.session.flush()
    for row in sorted(rows, key=lambda r: int(r["lineId"])):
        line = by_id.get(int(row["lineId"]))
        if not line:
            raise AssetError("Line not on this custody slip")
        q = parse_qty(row.get("qty"), "qty")
        if q > outstanding(line):
            raise AssetError(f"{line.asset_code}: only {outstanding(line):g} still out on this line")
        damaged = bool(row.get("damaged"))
        rl = AssetCustodyReturnLine(return_id=ret.id, custody_line_id=line.id, qty=q, damaged=damaged,
                                    remark=(row.get("remark") or "")[:500] or None)
        db.session.add(rl)
        db.session.flush()
        owner = line.owner_project_code
        move(line.batch, q, txn_type="ASSIGN_RETURN", ref_type="CUSTODY_RETURN", ref_id=ret.id,
             ref_line_id=rl.id, ref_no=c.custody_no, src=Slot(owner, c.project_code, "IN_USE"),
             dst=Slot(owner, c.project_code, "DAMAGED" if damaged else "AVAILABLE"),
             unit_ids=[line.unit_id] if line.unit_id else None, txn_date=rdate, user_id=user_id,
             remarks=f"Returned by {c.custodian_name}" + (" (damaged)" if damaged else "")
             + (f": {rl.remark}" if rl.remark else ""))
        line.qty_returned = d(line.qty_returned) + q
        if damaged:
            line.qty_damaged = d(line.qty_damaged) + q
        if line.unit_id:
            _set_custodian(line.unit_id, None)
    _refresh(c)
    db.session.commit()
    return res("Return recorded", {"id": c.id, "returnId": ret.id, "status": c.status}, 200)


def reverse_return(custody_id, ret_id, data, user_id):
    c = _get(custody_id, lock=True)
    _same_project(c, data)
    remark = (data.get("remark") or "").strip()
    if not remark:
        raise AssetError("Remark required")
    ret = AssetCustodyReturn.query.filter_by(id=ret_id, custody_id=c.id).populate_existing().with_for_update().first()
    if not ret:
        raise AssetError("Return not found", 404)
    if ret.is_reversed:
        raise AssetError("Already reversed")
    rows = AssetLedger.query.filter_by(ref_type="CUSTODY_RETURN", ref_id=ret.id,
                                       is_reversal=False, is_reversed=False).all()
    reverse_rows(rows, user_id, remark)
    for rl in ret.lines:
        line = rl.custody_line
        line.qty_returned = d(line.qty_returned) - d(rl.qty)
        if rl.damaged:
            line.qty_damaged = d(line.qty_damaged) - d(rl.qty)
        if line.unit_id:
            _set_custodian(line.unit_id, c)
    ret.is_reversed = True
    _refresh(c)
    db.session.commit()
    return res("Return reversed", {"id": c.id, "status": c.status}, 200)


def cancel(custody_id, data, user_id):
    c = _get(custody_id, lock=True)
    _same_project(c, data)
    remark = (data.get("remark") or "").strip()
    if not remark:
        raise AssetError("Remark required")
    if c.status == "CANCELLED":
        raise AssetError("Already cancelled")
    if any(not r.is_reversed for r in c.returns):
        raise AssetError("Reverse its returns first — or record the return instead of cancelling")
    rows = AssetLedger.query.filter_by(ref_type="CUSTODY", ref_id=c.id, is_reversal=False, is_reversed=False).all()
    reverse_rows(rows, user_id, remark)
    for line in c.lines:
        if line.unit_id:
            _set_custodian(line.unit_id, None)
    c.status, c.cancelled_by, c.cancelled_at, c.cancel_remarks = "CANCELLED", user_id, datetime.utcnow(), remark
    db.session.commit()
    return res("Custody slip cancelled", {"id": c.id, "status": c.status}, 200)


# ── read ─────────────────────────────────────────────────────────────────────

def _overdue(c):
    return bool(c.expected_return_date and c.expected_return_date < date.today() and c.status in LIVE)


def out(c, full=True, names=None):
    """names: {asset code: name} when a list has read them for all its rows."""
    codes = {x.asset_code for x in c.lines}
    names = asset_names(codes) if names is None else names
    total = sum((d(x.qty) for x in c.lines), Decimal(0))
    back = sum((d(x.qty_returned) for x in c.lines), Decimal(0))
    o = {
        "id": c.id, "custodyNo": c.custody_no, "projectCode": c.project_code, "issueDate": iso(c.issue_date),
        "custodianType": c.custodian_type, "employeeId": c.employee_id,
        "empCode": c.employee.emp_code if c.employee else None, "custodianName": c.custodian_name,
        "location": c.location, "purpose": c.purpose, "expectedReturnDate": iso(c.expected_return_date),
        "status": c.status, "overdue": _overdue(c), "remarks": c.remarks,
        "assets": ", ".join(f"{k} {names.get(k) or ''}".strip() for k in sorted(codes)),
        "totalQty": f(total), "returnedQty": f(back), "outstandingQty": f(total - back),
        "createdBy": c.creator.username if c.creator else None,
        "createdTs": c.created_at.isoformat() + "Z" if c.created_at else None,
        "cancelRemarks": c.cancel_remarks,
    }
    if full:
        o["lines"] = [{
            "id": x.id, "assetCode": x.asset_code, "assetName": names.get(x.asset_code),
            "batchId": x.batch_id, "batchNo": x.batch.batch_no if x.batch else None,
            "unitId": x.unit_id, "unitTag": x.unit.unit_tag if x.unit else None,
            "serialNo": x.unit.serial_no if x.unit else None,
            "ownerProjectCode": x.owner_project_code, "borrowed": x.owner_project_code != c.project_code,
            "qty": f(x.qty), "qtyReturned": f(x.qty_returned), "qtyDamaged": f(x.qty_damaged),
            "outstanding": f(outstanding(x)),
        } for x in c.lines]
        o["returns"] = [{
            "id": r.id, "returnDate": iso(r.return_date), "remarks": r.remarks, "isReversed": bool(r.is_reversed),
            "by": r.creator.username if r.creator else None, "createdAt": ts(r.created_at),
            "lines": [{"lineId": rl.custody_line_id, "qty": f(rl.qty), "damaged": bool(rl.damaged),
                       "remark": rl.remark, "assetCode": rl.custody_line.asset_code,
                       "unitTag": rl.custody_line.unit.unit_tag if rl.custody_line.unit else None}
                      for rl in r.lines],
        } for r in c.returns]
    return o


def get(custody_id):
    return res("Custody slip", out(_get(custody_id)), 200)


def list_(args):
    q = AssetCustody.query
    if args.get("projectCode"):
        q = q.filter(AssetCustody.project_code == args["projectCode"])
    if args.get("status"):
        q = q.filter(AssetCustody.status.in_(args["status"].split(",")))
    if args.get("employeeId"):
        q = q.filter(AssetCustody.employee_id == int(args["employeeId"]))
    slips = q.order_by(AssetCustody.id.desc()).all()
    names = asset_names(x.asset_code for c in slips for x in c.lines)
    rows = [out(c, full=False, names=names) for c in slips]
    if args.get("overdue") in ("1", "true"):
        rows = [r for r in rows if r["overdue"]]
    return res("Custody slips", rows, 200)


def custodians(args):
    """Employees for the custodian picker (active ones; optional search)."""
    q = Employee.query.filter(db.or_(Employee.employee_status.is_(None), Employee.employee_status != "Inactive"))
    s = (args.get("search") or "").strip()
    if s:
        q = q.filter(db.or_(Employee.full_name.ilike(f"%{s}%"), Employee.emp_code.ilike(f"%{s}%")))
    return res("Employees", [{"id": e.id, "empCode": e.emp_code, "name": e.full_name}
                             for e in q.order_by(Employee.full_name).limit(500).all()], 200)

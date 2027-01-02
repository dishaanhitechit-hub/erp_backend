"""L1 Schedule: the master schedule of a project, one activity per Sale Order line."""
import uuid as _uuid

from sqlalchemy import func

from app.extensions import db
from app.utils.pagination import paginate_query
from app.models.ogSaleOrder import OgSaleOrderMaster
from app.models.planning import PlanL1Schedule, PlanL1Activity, PlanProgressEntry
from app.response import res
from app.utils.date_utils import created_ts
from app.utils.row_lock import locked
from . import common as c

MODULE = c.L1_MODULE
OPEN_CHAIN = ("Draft", "Reback", "Approved") + tuple(f"Pending_L{i}" for i in range(1, 21))


def activity_key(item_type, item_id):
    return f"{item_type}:{item_id}"


def so_lines(so):
    """Every line of the order (Non-BOQ + BOQ, amendments included) keyed by activity key."""
    out = {}
    for kind, rows in (("non_boq", so.items), ("boq", so.boq_items)):
        for it in rows:
            out[activity_key(kind, it.id)] = {
                "activityKey": activity_key(kind, it.id), "itemType": kind, "soItemId": it.id,
                "slNo": it.sl_no, "itemCode": it.item_code, "itemName": it.item_name,
                "itemDescription": it.item_description, "unit": it.unit,
                "orderQty": c.f(it.order_qty or 0), "rate": c.f(it.rate or 0), "amount": c.f(it.amount or 0),
            }
    return out


def current_activities(project_code):
    """{activity_key: PlanL1Activity} from every current Approved L1 of the project."""
    rows = (PlanL1Activity.query.join(PlanL1Schedule)
            .filter(PlanL1Schedule.project_code == project_code, PlanL1Schedule.is_current.is_(True))
            .order_by(PlanL1Schedule.id, PlanL1Activity.sl_no).all())
    return {a.activity_key: a for a in rows}


def achieved_by_key(project_code, keys=None, upto=None, since=None):
    q = db.session.query(PlanProgressEntry.activity_key, func.coalesce(func.sum(PlanProgressEntry.qty), 0)) \
        .filter(PlanProgressEntry.project_code == project_code)
    if keys is not None:
        q = q.filter(PlanProgressEntry.activity_key.in_(list(keys) or [""]))
    if upto:
        q = q.filter(PlanProgressEntry.entry_date <= upto)
    if since:
        q = q.filter(PlanProgressEntry.entry_date >= since)
    return {k: v for k, v in q.group_by(PlanProgressEntry.activity_key).all()}


def _activity_dict(a, achieved=None):
    out = {
        "id": a.id, "slNo": a.sl_no, "activityKey": a.activity_key, "itemType": a.item_type,
        "soItemId": a.so_item_id, "itemCode": a.item_code, "itemName": a.item_name, "unit": a.unit,
        "orderQty": c.f(a.order_qty), "rate": c.f(a.rate), "plannedQty": c.f(a.planned_qty),
        "plannedValue": round(float(a.planned_qty or 0) * float(a.rate or 0), 2),
        "plannedStart": c.d(a.planned_start), "plannedFinish": c.d(a.planned_finish),
        "location": a.location, "remarks": a.remarks,
    }
    if achieved is not None:
        done = float(achieved.get(a.activity_key, 0) or 0)
        out["achievedQty"] = done
        out["achievedPct"] = round(done * 100 / float(a.planned_qty), 1) if a.planned_qty else None
    return out


def _detail(doc):
    keys = [a.activity_key for a in doc.activities]
    achieved = achieved_by_key(doc.project_code, keys)
    starts = [a.planned_start for a in doc.activities if a.planned_start]
    ends = [a.planned_finish for a in doc.activities if a.planned_finish]
    return {
        "id": doc.id, "l1No": doc.l1_no, "uuid": doc.l1_uuid, "projectCode": doc.project_code,
        "saleOrderId": doc.sale_order_id, "saleOrderNo": doc.sale_order_no, "saleOrderTitle": doc.sale_order_title,
        "title": doc.title,
        "startDate": c.d(min(starts)) if starts else None, "finishDate": c.d(max(ends)) if ends else None,
        "plannedValue": round(sum(float(a.planned_qty or 0) * float(a.rate or 0) for a in doc.activities), 2),
        **c.workflow_fields(doc),
        "activities": [_activity_dict(a, achieved) for a in doc.activities],
    }


def _get(l1_id, lock=False):
    doc = locked(PlanL1Schedule, l1_id) if lock else PlanL1Schedule.query.get(l1_id)
    if not doc:
        raise c.PlanError("L1 Schedule not found", 404)
    return doc


def _apply_activities(doc, so, rows):
    lines = so_lines(so)
    if not isinstance(rows, list):
        raise c.PlanError("activities must be a list")
    seen = set()
    doc.activities.clear()
    db.session.flush()
    for i, r in enumerate(rows, start=1):
        key = (r.get("activityKey") or "").strip()
        line = lines.get(key)
        if not line:
            raise c.PlanError(f"Row {i}: not a line of sale order {so.erp_no}")
        if key in seen:
            raise c.PlanError(f"Row {i}: {line['itemName']} is listed twice")
        seen.add(key)
        start = c.parse_date(r.get("plannedStart"), f"Row {i} start")
        finish = c.parse_date(r.get("plannedFinish"), f"Row {i} finish")
        if start and finish and finish < start:
            raise c.PlanError(f"Row {i}: finish is before start")
        qty = r.get("plannedQty")
        doc.activities.append(PlanL1Activity(
            sl_no=i, activity_key=key, item_type=line["itemType"], so_item_id=line["soItemId"],
            item_code=line["itemCode"], item_name=line["itemName"], unit=line["unit"],
            order_qty=line["orderQty"], rate=line["rate"],
            planned_qty=c.parse_qty(line["orderQty"] if qty in (None, "") else qty, f"Row {i} planned qty"),
            planned_start=start, planned_finish=finish,
            location=(r.get("location") or "").strip()[:200] or None,
            remarks=(r.get("remarks") or "").strip() or None,
        ))


def _check_submit(doc):
    if not doc.activities:
        raise c.PlanError("Add at least one activity")
    for a in doc.activities:
        if not a.planned_start or not a.planned_finish:
            raise c.PlanError(f"Row {a.sl_no} ({a.item_name}): planned start and finish are required")
        if not a.planned_qty or a.planned_qty <= 0:
            raise c.PlanError(f"Row {a.sl_no} ({a.item_name}): planned qty must be more than 0")


# ── lookups ──────────────────────────────────────────────────────────────────

@c.wrap
def sale_orders(args):
    project = c.need_project(args.get("projectCode"))
    rows = (OgSaleOrderMaster.query
            .filter(OgSaleOrderMaster.project_code == project, OgSaleOrderMaster.workflow_status == "Approved",
                    db.or_(OgSaleOrderMaster.status == "Active", OgSaleOrderMaster.status.is_(None)))
            .order_by(OgSaleOrderMaster.id.desc()).all())
    taken = {so_id for (so_id,) in db.session.query(PlanL1Schedule.sale_order_id)
             .filter(PlanL1Schedule.project_code == project, PlanL1Schedule.workflow_status.in_(OPEN_CHAIN))}
    return res("Sale orders", [{
        "id": r.id, "erpDocNumber": r.erp_no, "orderNo": r.order_no, "orderTitle": r.order_title,
        "totalAmount": c.f(r.total_amount or 0), "hasL1": r.id in taken,
    } for r in rows], 200)


@c.wrap
def sale_order_items(so_id):
    so = OgSaleOrderMaster.query.get(so_id)
    if not so:
        raise c.PlanError("Sale order not found", 404)
    return res("Sale order lines", {"saleOrderId": so.id, "erpDocNumber": so.erp_no, "orderTitle": so.order_title,
                                    "items": list(so_lines(so).values())}, 200)


# ── CRUD ─────────────────────────────────────────────────────────────────────

@c.wrap
def list_l1(args):
    project = c.need_project(args.get("projectCode"))
    q = PlanL1Schedule.query.filter(PlanL1Schedule.project_code == project)
    if args.get("workflowStatus"):
        q = q.filter(PlanL1Schedule.workflow_status == args["workflowStatus"])
    if args.get("currentOnly") in ("1", "true"):
        q = q.filter(PlanL1Schedule.is_current.is_(True))
    if args.get("search"):
        t = f"%{args['search'].strip()}%"
        q = q.filter(db.or_(PlanL1Schedule.l1_no.ilike(t), PlanL1Schedule.title.ilike(t),
                            PlanL1Schedule.sale_order_no.ilike(t), PlanL1Schedule.sale_order_title.ilike(t)))
    out = []
    docs = paginate_query(q.order_by(PlanL1Schedule.id.desc()))[0]
    c.read_usernames(docs)
    for doc in docs:
        starts = [a.planned_start for a in doc.activities if a.planned_start]
        ends = [a.planned_finish for a in doc.activities if a.planned_finish]
        out.append({
            "id": doc.id, "l1No": doc.l1_no, "title": doc.title, "saleOrderNo": doc.sale_order_no,
            "saleOrderTitle": doc.sale_order_title, "revisionNo": doc.revision_no or 0,
            "activityCount": len(doc.activities),
            "startDate": c.d(min(starts)) if starts else None, "finishDate": c.d(max(ends)) if ends else None,
            "workflowStatus": doc.workflow_status, "isCurrent": bool(doc.is_current), "status": doc.status,
            "createdBy": c.username(doc.created_by), "createdTs": created_ts(doc.created_at),
        })
    return res("L1 Schedules", out, 200)


@c.wrap
def create_l1(data, user_id):
    user_id = c.uid(user_id)
    project = c.need_project(data.get("projectCode"))
    so = OgSaleOrderMaster.query.get(data.get("saleOrderId") or 0)
    if not so or so.project_code != project:
        raise c.PlanError("Pick an Approved sale order of this project")
    if so.workflow_status != "Approved":
        raise c.PlanError("The sale order must be Approved first")
    existing = PlanL1Schedule.query.filter(PlanL1Schedule.sale_order_id == so.id,
                                           PlanL1Schedule.workflow_status.in_(OPEN_CHAIN)).first()
    if existing:
        raise c.PlanError(f"{existing.l1_no} already covers this sale order — open it (or Revise it) instead", 409)
    doc = PlanL1Schedule(
        l1_no=c.next_no(PlanL1Schedule, "l1_no", "L1S", 781001), l1_uuid=str(_uuid.uuid4()),
        project_code=project, sale_order_id=so.id, sale_order_no=so.erp_no, sale_order_title=so.order_title,
        title=(data.get("title") or so.order_title or "")[:200], remarks=data.get("remarks") or None,
        created_by=user_id, updated_by=user_id, workflow_status="Draft",
    )
    db.session.add(doc)
    _apply_activities(doc, so, data.get("activities") or [])
    db.session.commit()
    return res("L1 Schedule saved as Draft", _detail(doc), 201)


@c.wrap
def get_l1(l1_id):
    return res("L1 Schedule", _detail(_get(l1_id)), 200)


@c.wrap
def get_l1_by_uuid(l1_uuid):
    doc = PlanL1Schedule.query.filter_by(l1_uuid=l1_uuid).first()
    if not doc:
        raise c.PlanError("L1 Schedule not found", 404)
    return res("L1 Schedule", _detail(doc), 200)


@c.wrap
def edit_l1(l1_id, data, user_id):
    doc = _get(l1_id, lock=True)
    c.require_editable(doc)
    if "title" in data:
        doc.title = (data.get("title") or "")[:200] or doc.title
    if "remarks" in data:
        doc.remarks = data.get("remarks") or None
    if "activities" in data:
        _apply_activities(doc, OgSaleOrderMaster.query.get(doc.sale_order_id), data["activities"])
    doc.updated_by = c.uid(user_id)
    db.session.commit()
    return res("L1 Schedule updated", _detail(doc), 200)


@c.wrap
def delete_l1(l1_id, user_id):
    doc = _get(l1_id, lock=True)
    if doc.workflow_status != "Draft" or doc.submitted_at:
        raise c.PlanError("Only a Draft that was never submitted can be deleted")
    db.session.delete(doc)
    db.session.commit()
    return res("Draft deleted", [], 200)


@c.wrap
def revise_l1(l1_id, user_id):
    """Approved & current → new Draft revision (copy). Old one stays live until the new one is approved."""
    user_id = c.uid(user_id)
    doc = _get(l1_id, lock=True)
    if doc.workflow_status != "Approved" or not doc.is_current:
        raise c.PlanError("Only the current Approved L1 can be revised")
    open_rev = PlanL1Schedule.query.filter(PlanL1Schedule.parent_id == doc.id,
                                           PlanL1Schedule.workflow_status != "Rejected").first()
    if open_rev:
        raise c.PlanError(f"Revision {open_rev.l1_no} is already open", 409)
    new = PlanL1Schedule(
        l1_no=c.next_no(PlanL1Schedule, "l1_no", "L1S", 781001), l1_uuid=str(_uuid.uuid4()),
        project_code=doc.project_code, sale_order_id=doc.sale_order_id, sale_order_no=doc.sale_order_no,
        sale_order_title=doc.sale_order_title, title=doc.title, remarks=doc.remarks,
        parent_id=doc.id, revision_no=(doc.revision_no or 0) + 1,
        created_by=user_id, updated_by=user_id, workflow_status="Draft",
    )
    for a in doc.activities:
        new.activities.append(PlanL1Activity(
            sl_no=a.sl_no, activity_key=a.activity_key, item_type=a.item_type, so_item_id=a.so_item_id,
            item_code=a.item_code, item_name=a.item_name, unit=a.unit, order_qty=a.order_qty, rate=a.rate,
            planned_qty=a.planned_qty, planned_start=a.planned_start, planned_finish=a.planned_finish,
            location=a.location, remarks=a.remarks))
    db.session.add(new)
    db.session.commit()
    return res(f"Revision R{new.revision_no} created as Draft", _detail(new), 201)


# ── workflow ─────────────────────────────────────────────────────────────────

@c.wrap
def submit_l1(l1_id, user_id):
    return c.submit(_get(l1_id, lock=True), MODULE, c.uid(user_id), _check_submit)


@c.wrap
def approve_l1(l1_id, user_id, comments=None):
    return c.approve(_get(l1_id, lock=True), MODULE, c.uid(user_id), comments)


@c.wrap
def reback_l1(l1_id, user_id, comments=None):
    return c.reback(_get(l1_id, lock=True), MODULE, c.uid(user_id), comments)


@c.wrap
def reject_l1(l1_id, user_id, comments=None):
    return c.reject(_get(l1_id, lock=True), MODULE, c.uid(user_id), comments)


@c.wrap
def history_l1(l1_id):
    return c.history(_get(l1_id), MODULE)


@c.wrap
def my_status_l1(l1_id, user_id):
    return c.my_status(_get(l1_id), MODULE, c.uid(user_id))


@c.wrap
def current_l1(args):
    """All live activities of the project (every current L1) — Monthly / Achievement use this."""
    project = c.need_project(args.get("projectCode"))
    acts = current_activities(project)
    achieved = achieved_by_key(project, acts.keys())
    return res("Current activities", [
        {**_activity_dict(a, achieved), "l1No": a.l1.l1_no, "saleOrderNo": a.l1.sale_order_no}
        for a in acts.values()], 200)



"""Monthly Plan: the month's target qty per live L1 activity (approval path)."""
import uuid as _uuid
from datetime import timedelta

from app.extensions import db
from app.utils.pagination import paginate_query
from app.models.planning import PlanMonthlyPlan, PlanMonthlyItem
from app.response import res
from app.utils.date_utils import created_ts
from app.utils.row_lock import locked
from . import common as c
from .l1 import current_activities, achieved_by_key

MODULE = c.MONTHLY_MODULE
OPEN_CHAIN = ("Draft", "Reback", "Approved") + tuple(f"Pending_L{i}" for i in range(1, 21))


def planned_to_date(a, upto):
    """Linear plan: qty the L1 expects done by `upto` (inclusive)."""
    if not a.planned_start or not a.planned_finish or not a.planned_qty:
        return 0.0
    if upto < a.planned_start:
        return 0.0
    if upto >= a.planned_finish:
        return float(a.planned_qty)
    total = (a.planned_finish - a.planned_start).days + 1
    done = (upto - a.planned_start).days + 1
    return float(a.planned_qty) * done / total


def suggested_target(a, month, achieved_before):
    """Catch-up target: plan due by month end minus what is already done; never more than what is left."""
    end = c.month_end(month)
    remaining = max(0.0, float(a.planned_qty or 0) - achieved_before)
    return round(min(remaining, max(0.0, planned_to_date(a, end) - achieved_before)), 3)


def other_month_targets(project, month, exclude_id=None):
    """{activity_key: sum of targets in other months' current Approved plans}."""
    q = (db.session.query(PlanMonthlyItem.activity_key, db.func.sum(PlanMonthlyItem.target_qty))
         .join(PlanMonthlyPlan)
         .filter(PlanMonthlyPlan.project_code == project, PlanMonthlyPlan.is_current.is_(True),
                 PlanMonthlyPlan.plan_month != month))
    if exclude_id:
        q = q.filter(PlanMonthlyPlan.id != exclude_id)
    return {k: float(v or 0) for k, v in q.group_by(PlanMonthlyItem.activity_key).all()}


def current_plan(project, month):
    return PlanMonthlyPlan.query.filter_by(project_code=project, plan_month=month, is_current=True).first()


def _warnings(doc, acts):
    other = other_month_targets(doc.project_code, doc.plan_month, doc.id)
    out = []
    for it in doc.items:
        a = acts.get(it.activity_key)
        if not a:
            out.append(f"{it.item_name}: no longer in the live L1 Schedule")
            continue
        total = other.get(it.activity_key, 0) + float(it.target_qty or 0)
        if a.planned_qty and total > float(a.planned_qty) + 1e-6:
            out.append(f"{it.item_name}: monthly targets add up to {total:g} {it.unit or ''}, "
                       f"more than the planned {float(a.planned_qty):g}")
    return out


def _detail(doc):
    acts = current_activities(doc.project_code)
    keys = [i.activity_key for i in doc.items]
    start, end = doc.plan_month, c.month_end(doc.plan_month)
    in_month = achieved_by_key(doc.project_code, keys, upto=end, since=start)
    total = achieved_by_key(doc.project_code, keys)
    items = []
    for it in doc.items:
        a = acts.get(it.activity_key)
        done = float(in_month.get(it.activity_key, 0) or 0)
        items.append({
            "id": it.id, "slNo": it.sl_no, "activityKey": it.activity_key, "itemCode": it.item_code,
            "itemName": it.item_name, "unit": it.unit, "targetQty": c.f(it.target_qty), "remarks": it.remarks,
            "rate": c.f(a.rate) if a else None,
            "targetValue": round(float(it.target_qty or 0) * float(a.rate or 0), 2) if a else None,
            "plannedQty": c.f(a.planned_qty) if a else None,
            "plannedStart": c.d(a.planned_start) if a else None, "plannedFinish": c.d(a.planned_finish) if a else None,
            "achievedInMonth": done, "achievedTotal": float(total.get(it.activity_key, 0) or 0),
            "achievedPct": round(done * 100 / float(it.target_qty), 1) if it.target_qty else None,
        })
    return {
        "id": doc.id, "monthlyNo": doc.monthly_no, "uuid": doc.monthly_uuid, "projectCode": doc.project_code,
        "month": doc.plan_month.strftime("%Y-%m"), "monthLabel": doc.plan_month.strftime("%b %Y"),
        "targetValue": round(sum(i["targetValue"] or 0 for i in items), 2),
        **c.workflow_fields(doc), "items": items, "warnings": _warnings(doc, acts),
    }


def _get(mid, lock=False):
    doc = locked(PlanMonthlyPlan, mid) if lock else PlanMonthlyPlan.query.get(mid)
    if not doc:
        raise c.PlanError("Monthly plan not found", 404)
    return doc


def _apply_items(doc, rows):
    acts = current_activities(doc.project_code)
    if not acts:
        raise c.PlanError("This project has no Approved L1 Schedule yet — approve one first")
    if not isinstance(rows, list):
        raise c.PlanError("items must be a list")
    doc.items.clear()
    db.session.flush()
    seen = set()
    n = 0
    for i, r in enumerate(rows, start=1):
        key = (r.get("activityKey") or "").strip()
        a = acts.get(key)
        if not a:
            raise c.PlanError(f"Row {i}: not an activity of the live L1 Schedule")
        if key in seen:
            raise c.PlanError(f"Row {i}: {a.item_name} is listed twice")
        seen.add(key)
        qty = c.parse_qty(r.get("targetQty"), f"Row {i} target qty")
        if qty == 0:
            continue  # blank rows are simply not part of the plan
        n += 1
        doc.items.append(PlanMonthlyItem(sl_no=n, activity_key=key, item_code=a.item_code, item_name=a.item_name,
                                         unit=a.unit, target_qty=qty, remarks=(r.get("remarks") or "").strip() or None))


def _check_submit(doc):
    if not doc.items:
        raise c.PlanError("Give a target for at least one activity")


@c.wrap
def prefill(args):
    """Rows for a new month: every live activity whose window touches the month (+ ones behind plan)."""
    project = c.need_project(args.get("projectCode"))
    month = c.parse_month(args.get("month"))
    end = c.month_end(month)
    acts = current_activities(project)
    if not acts:
        raise c.PlanError("This project has no Approved L1 Schedule yet — approve one first")
    before = achieved_by_key(project, acts.keys(), upto=month - timedelta(days=1))
    other = other_month_targets(project, month)
    rows = []
    for a in acts.values():
        done = float(before.get(a.activity_key, 0) or 0)
        in_window = a.planned_start and a.planned_finish and a.planned_start <= end and a.planned_finish >= month
        behind = a.planned_finish and a.planned_finish < month and done < float(a.planned_qty or 0)
        sug = suggested_target(a, month, done)
        rows.append({
            "activityKey": a.activity_key, "l1No": a.l1.l1_no, "itemCode": a.item_code, "itemName": a.item_name,
            "unit": a.unit, "rate": c.f(a.rate), "plannedQty": c.f(a.planned_qty),
            "plannedStart": c.d(a.planned_start), "plannedFinish": c.d(a.planned_finish),
            "achievedBefore": done, "otherMonthTargets": other.get(a.activity_key, 0),
            "suggestedQty": sug, "inWindow": bool(in_window), "behind": bool(behind),
        })
    existing = PlanMonthlyPlan.query.filter(PlanMonthlyPlan.project_code == project, PlanMonthlyPlan.plan_month == month,
                                            PlanMonthlyPlan.workflow_status.in_(OPEN_CHAIN)).first()
    return res("Prefill", {"month": month.strftime("%Y-%m"), "rows": rows,
                           "existingId": existing.id if existing else None,
                           "existingNo": existing.monthly_no if existing else None}, 200)


@c.wrap
def list_monthly(args):
    project = c.need_project(args.get("projectCode"))
    q = PlanMonthlyPlan.query.filter(PlanMonthlyPlan.project_code == project)
    if args.get("workflowStatus"):
        q = q.filter(PlanMonthlyPlan.workflow_status == args["workflowStatus"])
    if args.get("currentOnly") in ("1", "true"):
        q = q.filter(PlanMonthlyPlan.is_current.is_(True))
    if args.get("month"):
        q = q.filter(PlanMonthlyPlan.plan_month == c.parse_month(args["month"]))
    docs = paginate_query(q.order_by(PlanMonthlyPlan.plan_month.desc(), PlanMonthlyPlan.id.desc()))[0]
    c.read_usernames(docs)
    out = [{
        "id": doc.id, "monthlyNo": doc.monthly_no, "month": doc.plan_month.strftime("%Y-%m"),
        "monthLabel": doc.plan_month.strftime("%b %Y"), "revisionNo": doc.revision_no or 0,
        "itemCount": len(doc.items), "workflowStatus": doc.workflow_status, "isCurrent": bool(doc.is_current),
        "status": doc.status, "createdBy": c.username(doc.created_by), "createdTs": created_ts(doc.created_at),
    } for doc in docs]
    return res("Monthly plans", out, 200)


@c.wrap
def create_monthly(data, user_id):
    user_id = c.uid(user_id)
    project = c.need_project(data.get("projectCode"))
    month = c.parse_month(data.get("month"))
    existing = PlanMonthlyPlan.query.filter(PlanMonthlyPlan.project_code == project, PlanMonthlyPlan.plan_month == month,
                                            PlanMonthlyPlan.workflow_status.in_(OPEN_CHAIN)).first()
    if existing:
        raise c.PlanError(f"{existing.monthly_no} already plans {month:%b %Y} — open it (or Revise it) instead", 409)
    doc = PlanMonthlyPlan(monthly_no=c.next_no(PlanMonthlyPlan, "monthly_no", "MPL", 781002),
                          monthly_uuid=str(_uuid.uuid4()), project_code=project, plan_month=month,
                          remarks=data.get("remarks") or None, created_by=user_id, updated_by=user_id,
                          workflow_status="Draft")
    db.session.add(doc)
    _apply_items(doc, data.get("items") or [])
    db.session.commit()
    return res("Monthly plan saved as Draft", _detail(doc), 201)


@c.wrap
def get_monthly(mid):
    return res("Monthly plan", _detail(_get(mid)), 200)


@c.wrap
def edit_monthly(mid, data, user_id):
    doc = _get(mid, lock=True)
    c.require_editable(doc)
    if "remarks" in data:
        doc.remarks = data.get("remarks") or None
    if "items" in data:
        _apply_items(doc, data["items"])
    doc.updated_by = c.uid(user_id)
    db.session.commit()
    return res("Monthly plan updated", _detail(doc), 200)


@c.wrap
def delete_monthly(mid, user_id):
    doc = _get(mid, lock=True)
    if doc.workflow_status != "Draft" or doc.submitted_at:
        raise c.PlanError("Only a Draft that was never submitted can be deleted")
    db.session.delete(doc)
    db.session.commit()
    return res("Draft deleted", [], 200)


@c.wrap
def revise_monthly(mid, user_id):
    user_id = c.uid(user_id)
    doc = _get(mid, lock=True)
    if doc.workflow_status != "Approved" or not doc.is_current:
        raise c.PlanError("Only the current Approved plan can be revised")
    open_rev = PlanMonthlyPlan.query.filter(PlanMonthlyPlan.parent_id == doc.id,
                                            PlanMonthlyPlan.workflow_status != "Rejected").first()
    if open_rev:
        raise c.PlanError(f"Revision {open_rev.monthly_no} is already open", 409)
    new = PlanMonthlyPlan(monthly_no=c.next_no(PlanMonthlyPlan, "monthly_no", "MPL", 781002),
                          monthly_uuid=str(_uuid.uuid4()), project_code=doc.project_code, plan_month=doc.plan_month,
                          remarks=doc.remarks, parent_id=doc.id, revision_no=(doc.revision_no or 0) + 1,
                          created_by=user_id, updated_by=user_id, workflow_status="Draft")
    for it in doc.items:
        new.items.append(PlanMonthlyItem(sl_no=it.sl_no, activity_key=it.activity_key, item_code=it.item_code,
                                         item_name=it.item_name, unit=it.unit, target_qty=it.target_qty,
                                         remarks=it.remarks))
    db.session.add(new)
    db.session.commit()
    return res(f"Revision R{new.revision_no} created as Draft", _detail(new), 201)


@c.wrap
def submit_monthly(mid, user_id):
    return c.submit(_get(mid, lock=True), MODULE, c.uid(user_id), _check_submit)


@c.wrap
def approve_monthly(mid, user_id, comments=None):
    return c.approve(_get(mid, lock=True), MODULE, c.uid(user_id), comments)


@c.wrap
def reback_monthly(mid, user_id, comments=None):
    return c.reback(_get(mid, lock=True), MODULE, c.uid(user_id), comments)


@c.wrap
def reject_monthly(mid, user_id, comments=None):
    return c.reject(_get(mid, lock=True), MODULE, c.uid(user_id), comments)


@c.wrap
def history_monthly(mid):
    return c.history(_get(mid), MODULE)


@c.wrap
def my_status_monthly(mid, user_id):
    return c.my_status(_get(mid), MODULE, c.uid(user_id))



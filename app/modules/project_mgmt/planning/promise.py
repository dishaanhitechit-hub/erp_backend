"""Promise Schedule: milestone dates promised to the client, every change kept with its reason."""
import uuid as _uuid
from datetime import timedelta

from app.extensions import db
from app.models.planning import PlanPromiseMilestone, PlanPromiseRevision
from app.response import res
from app.utils.date_utils import created_ts
from . import common as c
from .l1 import current_activities, achieved_by_key

DUE_SOON_DAYS = 7


def promise_state(m, today=None):
    today = today or c.today()
    if m.actual_date:
        return "Achieved on time" if m.actual_date <= m.revised_date else "Achieved late"
    if m.revised_date < today:
        return "Overdue"
    if m.revised_date <= today + timedelta(days=DUE_SOON_DAYS):
        return "Due soon"
    return "Open"


def _dict(m, full=False):
    slip = (m.revised_date - m.promised_date).days
    out = {
        "id": m.id, "milestoneNo": m.milestone_no, "uuid": m.milestone_uuid, "projectCode": m.project_code,
        "title": m.title, "description": m.description, "clientRef": m.client_ref,
        "promisedDate": c.d(m.promised_date), "revisedDate": c.d(m.revised_date), "actualDate": c.d(m.actual_date),
        "slipDays": slip, "revisionCount": len(m.revisions), "state": promise_state(m),
        "lateByDays": (m.actual_date - m.revised_date).days if m.actual_date and m.actual_date > m.revised_date else 0,
        "activityKeys": m.activity_keys or [],
        "createdBy": m.creator.username if m.creator else None, "createdTs": created_ts(m.created_at),
    }
    if full:
        out["revisions"] = [{
            "id": r.id, "oldDate": c.d(r.old_date), "newDate": c.d(r.new_date), "reason": r.reason,
            "revisedBy": r.reviser.username if r.reviser else None, "revisedAt": c.ts(r.revised_at),
        } for r in m.revisions]
        keys = m.activity_keys or []
        if keys:
            acts = current_activities(m.project_code)
            done = achieved_by_key(m.project_code, keys)
            out["activities"] = [{
                "activityKey": k, "itemName": acts[k].item_name if k in acts else k,
                "unit": acts[k].unit if k in acts else None,
                "plannedQty": c.f(acts[k].planned_qty) if k in acts else None,
                "doneQty": float(done.get(k, 0) or 0),
            } for k in keys]
        else:
            out["activities"] = []
    return out


def _get(mid):
    m = PlanPromiseMilestone.query.get(mid)
    if not m or m.status == "Deleted":
        raise c.PlanError("Milestone not found", 404)
    return m


def _keys(project, keys):
    if keys in (None, ""):
        return []
    if not isinstance(keys, list):
        raise c.PlanError("activityKeys must be a list")
    acts = current_activities(project)
    for k in keys:
        if k not in acts:
            raise c.PlanError(f"{k} is not an activity of the live L1 Schedule")
    return list(dict.fromkeys(keys))


@c.wrap
def list_promises(args):
    project = c.need_project(args.get("projectCode"))
    rows = (PlanPromiseMilestone.query.filter(PlanPromiseMilestone.project_code == project,
                                              PlanPromiseMilestone.status != "Deleted")
            .order_by(PlanPromiseMilestone.revised_date, PlanPromiseMilestone.id).all())
    out = [_dict(m) for m in rows]
    if args.get("state"):
        out = [m for m in out if m["state"] == args["state"]]
    counts = {}
    for m in (_dict(x) for x in rows):
        counts[m["state"]] = counts.get(m["state"], 0) + 1
    return res("Promise schedule", {"items": out, "counts": counts}, 200)


@c.wrap
def create_promise(data, user_id):
    user_id = c.uid(user_id)
    project = c.need_project(data.get("projectCode"))
    title = (data.get("title") or "").strip()
    if not title:
        raise c.PlanError("Title is required")
    promised = c.parse_date(data.get("promisedDate"), "Promised date", required=True)
    m = PlanPromiseMilestone(
        milestone_no=c.next_no(PlanPromiseMilestone, "milestone_no", "PRM", 781003),
        milestone_uuid=str(_uuid.uuid4()), project_code=project, title=title[:300],
        description=(data.get("description") or "").strip() or None,
        client_ref=(data.get("clientRef") or "").strip()[:200] or None,
        promised_date=promised, revised_date=promised,
        activity_keys=_keys(project, data.get("activityKeys")), created_by=user_id, updated_by=user_id)
    db.session.add(m)
    db.session.commit()
    return res("Milestone added", _dict(m, True), 201)


@c.wrap
def get_promise(mid):
    return res("Milestone", _dict(_get(mid), True), 200)


@c.wrap
def edit_promise(mid, data, user_id):
    """Text and links only — the date changes through revise-date (with a reason)."""
    m = _get(mid)
    if "title" in data:
        t = (data.get("title") or "").strip()
        if not t:
            raise c.PlanError("Title is required")
        m.title = t[:300]
    if "description" in data:
        m.description = (data.get("description") or "").strip() or None
    if "clientRef" in data:
        m.client_ref = (data.get("clientRef") or "").strip()[:200] or None
    if "activityKeys" in data:
        m.activity_keys = _keys(m.project_code, data.get("activityKeys"))
    if "promisedDate" in data and c.parse_date(data["promisedDate"], "Promised date") != m.promised_date:
        raise c.PlanError("The promised date cannot be edited — use Revise date with a reason")
    m.updated_by = c.uid(user_id)
    db.session.commit()
    return res("Milestone updated", _dict(m, True), 200)


@c.wrap
def revise_date(mid, data, user_id):
    m = _get(mid)
    if m.actual_date:
        raise c.PlanError("Already achieved — clear the actual date first")
    new = c.parse_date(data.get("newDate"), "New date", required=True)
    reason = (data.get("reason") or "").strip()
    if not reason:
        raise c.PlanError("Give the reason for the new date")
    if new == m.revised_date:
        raise c.PlanError("That is already the promised date")
    m.revisions.append(PlanPromiseRevision(old_date=m.revised_date, new_date=new, reason=reason,
                                           revised_by=c.uid(user_id)))
    m.revised_date = new
    m.updated_by = c.uid(user_id)
    db.session.commit()
    return res("Date revised", _dict(m, True), 200)


@c.wrap
def achieve(mid, data, user_id):
    """Set (or clear with actualDate=null) the date it was really achieved."""
    m = _get(mid)
    actual = c.parse_date(data.get("actualDate"), "Actual date")
    if actual and actual > c.today():
        raise c.PlanError("Actual date cannot be in the future")
    m.actual_date = actual
    m.updated_by = c.uid(user_id)
    db.session.commit()
    return res("Marked achieved" if actual else "Achievement cleared", _dict(m, True), 200)


@c.wrap
def delete_promise(mid, user_id):
    m = _get(mid)
    if m.revisions or m.actual_date:
        raise c.PlanError("A milestone with revisions or an actual date is history — it cannot be deleted")
    m.status = "Deleted"
    m.updated_by = c.uid(user_id)
    db.session.commit()
    return res("Milestone deleted", [], 200)

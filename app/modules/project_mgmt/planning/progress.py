"""Micro plan (weekly split), daily progress entries and the Job Achievement report."""
from datetime import timedelta

from app.extensions import db
from app.utils.pagination import paginate_query
from app.models.planning import PlanMonthlyPlan, PlanMicroItem, PlanProgressEntry
from app.models.user import User
from app.response import res
from app.utils.date_utils import created_ts
from . import common as c
from .l1 import current_activities, achieved_by_key
from .monthly import current_plan, planned_to_date


def week_starts(month):
    """Mondays of the weeks that touch the month."""
    first = month - timedelta(days=month.weekday())
    end = c.month_end(month)
    out, w = [], first
    while w <= end:
        out.append(w)
        w += timedelta(days=7)
    return out


def _week_of(d):
    return d - timedelta(days=d.weekday())


# ── Micro plan ───────────────────────────────────────────────────────────────

def _micro_payload(doc):
    weeks = week_starts(doc.plan_month)
    rows = {(m.activity_key, m.week_start): m for m in
            PlanMicroItem.query.filter_by(monthly_id=doc.id).all()}
    m_start, m_end = doc.plan_month, c.month_end(doc.plan_month)
    entries = (db.session.query(PlanProgressEntry.activity_key, PlanProgressEntry.entry_date, PlanProgressEntry.qty)
               .filter(PlanProgressEntry.project_code == doc.project_code,
                       PlanProgressEntry.entry_date >= weeks[0], PlanProgressEntry.entry_date <= weeks[-1] + timedelta(days=6))
               .all())
    done = {}
    for k, dt, q in entries:
        done[(k, _week_of(dt))] = done.get((k, _week_of(dt)), 0) + float(q or 0)
    items, warnings = [], []
    for it in doc.items:
        cells, total = [], 0.0
        for w in weeks:
            m = rows.get((it.activity_key, w))
            q = float(m.target_qty) if m else 0.0
            total += q
            cells.append({
                "weekStart": c.d(w), "targetQty": q if m else None,
                "responsibleUserId": m.responsible_user_id if m else None,
                "responsibleName": m.responsible_name if m else None,
                "location": m.location if m else None, "remarks": m.remarks if m else None,
                "achievedQty": round(done.get((it.activity_key, w), 0.0), 4),
            })
        if total > float(it.target_qty or 0) + 1e-6:
            warnings.append(f"{it.item_name}: weeks add up to {total:g}, more than the month target "
                            f"{float(it.target_qty):g}")
        items.append({"activityKey": it.activity_key, "itemCode": it.item_code, "itemName": it.item_name,
                      "unit": it.unit, "monthTarget": c.f(it.target_qty), "weekTotal": round(total, 4),
                      "weeks": cells})
    return {
        "monthlyId": doc.id, "monthlyNo": doc.monthly_no, "projectCode": doc.project_code,
        "month": doc.plan_month.strftime("%Y-%m"), "monthLabel": doc.plan_month.strftime("%b %Y"),
        "monthStart": c.d(m_start), "monthEnd": c.d(m_end), "workflowStatus": doc.workflow_status,
        "isCurrent": bool(doc.is_current), "editable": doc.workflow_status == "Approved" and bool(doc.is_current),
        "weeks": [c.d(w) for w in weeks], "items": items, "warnings": warnings,
    }


def _monthly(mid):
    doc = PlanMonthlyPlan.query.get(mid)
    if not doc:
        raise c.PlanError("Monthly plan not found", 404)
    return doc


@c.wrap
def get_micro(mid):
    return res("Micro plan", _micro_payload(_monthly(mid)), 200)


@c.wrap
def get_micro_for_month(args):
    project = c.need_project(args.get("projectCode"))
    month = c.parse_month(args.get("month"))
    doc = current_plan(project, month)
    if not doc:
        raise c.PlanError(f"No Approved monthly plan for {month:%b %Y} yet", 404)
    return res("Micro plan", _micro_payload(doc), 200)


@c.wrap
def save_micro(mid, data, user_id):
    user_id = c.uid(user_id)
    doc = _monthly(mid)
    if doc.workflow_status != "Approved" or not doc.is_current:
        raise c.PlanError("Weeks can be planned only on the current Approved monthly plan")
    rows = data.get("rows")
    if not isinstance(rows, list):
        raise c.PlanError("rows must be a list")
    keys = {it.activity_key for it in doc.items}
    weeks = set(week_starts(doc.plan_month))
    PlanMicroItem.query.filter_by(monthly_id=doc.id).delete()
    seen = set()
    for i, r in enumerate(rows, start=1):
        key = (r.get("activityKey") or "").strip()
        if key not in keys:
            raise c.PlanError(f"Row {i}: activity is not in {doc.monthly_no}")
        w = c.parse_date(r.get("weekStart"), f"Row {i} week", required=True)
        if w not in weeks:
            raise c.PlanError(f"Row {i}: {w} is not a week (Monday) of {doc.plan_month:%b %Y}")
        if (key, w) in seen:
            raise c.PlanError(f"Row {i}: same activity and week twice")
        seen.add((key, w))
        qty = c.parse_qty(r.get("targetQty"), f"Row {i} target")
        rid = r.get("responsibleUserId") or None
        name = (r.get("responsibleName") or "").strip() or None
        if rid:
            u = User.query.get(int(rid))
            if not u:
                raise c.PlanError(f"Row {i}: responsible person not found")
            name = name or u.username
        if qty == 0 and not name and not r.get("location") and not r.get("remarks"):
            continue
        db.session.add(PlanMicroItem(project_code=doc.project_code, monthly_id=doc.id, activity_key=key, week_start=w,
                                     target_qty=qty, responsible_user_id=rid, responsible_name=name,
                                     location=(r.get("location") or "").strip()[:200] or None,
                                     remarks=(r.get("remarks") or "").strip() or None, updated_by=user_id))
    db.session.commit()
    return res("Week plan saved", _micro_payload(doc), 200)


# ── daily progress entries ───────────────────────────────────────────────────

def _entry_dict(e, acts=None):
    a = (acts or {}).get(e.activity_key)
    return {
        "id": e.id, "projectCode": e.project_code, "activityKey": e.activity_key,
        "itemCode": a.item_code if a else None, "itemName": a.item_name if a else e.activity_key,
        "unit": a.unit if a else None, "entryDate": c.d(e.entry_date), "qty": c.f(e.qty),
        "location": e.location, "remarks": e.remarks,
        "createdBy": e.creator.username if e.creator else None, "createdTs": created_ts(e.created_at),
    }


@c.wrap
def day_sheet(args):
    """What the site engineer fills for one day: every live activity with its targets and progress."""
    project = c.need_project(args.get("projectCode"))
    day = c.parse_date(args.get("date"), "date") or c.today()
    acts = current_activities(project)
    month = day.replace(day=1)
    plan = current_plan(project, month)
    month_t = {it.activity_key: float(it.target_qty or 0) for it in (plan.items if plan else [])}
    week = _week_of(day)
    week_t = {}
    if plan:
        for m in PlanMicroItem.query.filter_by(monthly_id=plan.id, week_start=week).all():
            week_t[m.activity_key] = float(m.target_qty or 0)
    upto_yday = achieved_by_key(project, acts.keys(), upto=day - timedelta(days=1))
    in_month = achieved_by_key(project, acts.keys(), upto=day, since=month)
    in_week = achieved_by_key(project, acts.keys(), upto=day, since=week)
    todays = PlanProgressEntry.query.filter_by(project_code=project, entry_date=day).order_by(PlanProgressEntry.id).all()
    by_key = {}
    for e in todays:
        by_key.setdefault(e.activity_key, []).append(_entry_dict(e, acts))
    rows = []
    for a in acts.values():
        rows.append({
            "activityKey": a.activity_key, "l1No": a.l1.l1_no, "itemCode": a.item_code, "itemName": a.item_name,
            "unit": a.unit, "location": a.location, "plannedQty": c.f(a.planned_qty),
            "plannedStart": c.d(a.planned_start), "plannedFinish": c.d(a.planned_finish),
            "monthTarget": month_t.get(a.activity_key), "weekTarget": week_t.get(a.activity_key),
            "doneBeforeToday": float(upto_yday.get(a.activity_key, 0) or 0),
            "doneThisMonth": float(in_month.get(a.activity_key, 0) or 0),
            "doneThisWeek": float(in_week.get(a.activity_key, 0) or 0),
            "inPlanToday": bool(a.planned_start and a.planned_finish and a.planned_start <= day <= a.planned_finish),
            "entries": by_key.get(a.activity_key, []),
        })
    # activities in this month's plan / this week first, then by L1 order
    rows.sort(key=lambda r: (r["weekTarget"] is None, r["monthTarget"] is None, not r["inPlanToday"]))
    return res("Day sheet", {"date": c.d(day), "weekStart": c.d(week), "monthlyNo": plan.monthly_no if plan else None,
                             "rows": rows}, 200)


@c.wrap
def list_entries(args):
    project = c.need_project(args.get("projectCode"))
    q = PlanProgressEntry.query.filter(PlanProgressEntry.project_code == project)
    if args.get("from"):
        q = q.filter(PlanProgressEntry.entry_date >= c.parse_date(args["from"], "from"))
    if args.get("to"):
        q = q.filter(PlanProgressEntry.entry_date <= c.parse_date(args["to"], "to"))
    if args.get("activityKey"):
        q = q.filter(PlanProgressEntry.activity_key == args["activityKey"])
    acts = current_activities(project)
    rows = paginate_query(q.order_by(PlanProgressEntry.entry_date.desc(), PlanProgressEntry.id.desc()))[0]
    return res("Progress entries", [_entry_dict(e, acts) for e in rows], 200)


def _over_warnings(project, acts, keys):
    total = achieved_by_key(project, keys)
    out = []
    for k in keys:
        a = acts.get(k)
        if a and a.order_qty and float(total.get(k, 0) or 0) > float(a.order_qty) + 1e-6:
            out.append(f"{a.item_name}: done {float(total[k]):g} {a.unit or ''} is more than the order qty "
                       f"{float(a.order_qty):g}")
    return out


@c.wrap
def add_entries(data, user_id):
    user_id = c.uid(user_id)
    project = c.need_project(data.get("projectCode"))
    day = c.parse_date(data.get("entryDate"), "entryDate", required=True)
    if day > c.today():
        raise c.PlanError("Progress cannot be entered for a future date")
    rows = data.get("entries")
    if not isinstance(rows, list) or not rows:
        raise c.PlanError("Add at least one quantity")
    acts = current_activities(project)
    added, keys = [], set()
    for i, r in enumerate(rows, start=1):
        key = (r.get("activityKey") or "").strip()
        if key not in acts:
            raise c.PlanError(f"Row {i}: not an activity of the live L1 Schedule")
        qty = c.parse_qty(r.get("qty"), f"Row {i} qty", allow_zero=False)
        e = PlanProgressEntry(project_code=project, activity_key=key, entry_date=day, qty=qty,
                              location=(r.get("location") or "").strip()[:200] or None,
                              remarks=(r.get("remarks") or "").strip() or None,
                              created_by=user_id, updated_by=user_id)
        db.session.add(e)
        added.append(e)
        keys.add(key)
    db.session.commit()
    return res(f"{len(added)} quantit{'y' if len(added) == 1 else 'ies'} saved",
               {"entries": [_entry_dict(e, acts) for e in added], "warnings": _over_warnings(project, acts, keys)}, 201)


def _entry(eid):
    e = PlanProgressEntry.query.get(eid)
    if not e:
        raise c.PlanError("Entry not found", 404)
    return e


@c.wrap
def edit_entry(eid, data, user_id):
    e = _entry(eid)
    if "qty" in data:
        e.qty = c.parse_qty(data.get("qty"), "qty", allow_zero=False)
    if "entryDate" in data:
        day = c.parse_date(data.get("entryDate"), "entryDate", required=True)
        if day > c.today():
            raise c.PlanError("Progress cannot be entered for a future date")
        e.entry_date = day
    if "location" in data:
        e.location = (data.get("location") or "").strip()[:200] or None
    if "remarks" in data:
        e.remarks = (data.get("remarks") or "").strip() or None
    e.updated_by = c.uid(user_id)
    db.session.commit()
    acts = current_activities(e.project_code)
    return res("Entry updated", {**_entry_dict(e, acts),
                                 "warnings": _over_warnings(e.project_code, acts, {e.activity_key})}, 200)


@c.wrap
def delete_entry(eid, user_id):
    e = _entry(eid)
    db.session.delete(e)
    db.session.commit()
    return res("Entry deleted", [], 200)


# ── Job Achievement report ───────────────────────────────────────────────────

@c.wrap
def summary(args):
    """Per activity for a month: plan, targets and what was done (qty and value)."""
    project = c.need_project(args.get("projectCode"))
    month = c.parse_month(args.get("month") or c.today().strftime("%Y-%m"))
    end = c.month_end(month)
    as_of = min(end, c.today()) if month <= c.today() else end
    acts = current_activities(project)
    plan = current_plan(project, month)
    month_t = {it.activity_key: float(it.target_qty or 0) for it in (plan.items if plan else [])}
    in_month = achieved_by_key(project, acts.keys(), upto=end, since=month)
    to_date = achieved_by_key(project, acts.keys(), upto=end)
    rows, tot = [], {"plannedValue": 0.0, "planToDateValue": 0.0, "monthTargetValue": 0.0,
                     "monthDoneValue": 0.0, "doneValue": 0.0}
    for a in acts.values():
        rate = float(a.rate or 0)
        planned = float(a.planned_qty or 0)
        ptd = planned_to_date(a, as_of)
        mt = month_t.get(a.activity_key)
        md = float(in_month.get(a.activity_key, 0) or 0)
        done = float(to_date.get(a.activity_key, 0) or 0)
        if done >= planned > 0:
            state = "Completed"
        elif ptd > 0 and done + 1e-6 < ptd * 0.9:
            state = "Behind"
        elif done > 0:
            state = "On track"
        else:
            state = "Not started"
        rows.append({
            "activityKey": a.activity_key, "l1No": a.l1.l1_no, "itemCode": a.item_code, "itemName": a.item_name,
            "unit": a.unit, "rate": rate, "plannedQty": planned,
            "plannedStart": c.d(a.planned_start), "plannedFinish": c.d(a.planned_finish),
            "planToDateQty": round(ptd, 4), "monthTargetQty": mt, "monthDoneQty": md, "doneQty": done,
            "monthPct": round(md * 100 / mt, 1) if mt else None,
            "overallPct": round(done * 100 / planned, 1) if planned else None,
            "doneValue": round(done * rate, 2), "monthDoneValue": round(md * rate, 2), "state": state,
        })
        tot["plannedValue"] += planned * rate
        tot["planToDateValue"] += ptd * rate
        tot["monthTargetValue"] += (mt or 0) * rate
        tot["monthDoneValue"] += md * rate
        tot["doneValue"] += done * rate
    tot = {k: round(v, 2) for k, v in tot.items()}
    tot["overallPct"] = round(tot["doneValue"] * 100 / tot["plannedValue"], 1) if tot["plannedValue"] else None
    tot["planToDatePct"] = round(tot["planToDateValue"] * 100 / tot["plannedValue"], 1) if tot["plannedValue"] else None
    tot["monthPct"] = round(tot["monthDoneValue"] * 100 / tot["monthTargetValue"], 1) if tot["monthTargetValue"] else None
    return res("Job achievement", {"month": month.strftime("%Y-%m"), "monthLabel": month.strftime("%b %Y"),
                                   "asOf": c.d(as_of), "monthlyNo": plan.monthly_no if plan else None,
                                   "totals": tot, "rows": rows}, 200)

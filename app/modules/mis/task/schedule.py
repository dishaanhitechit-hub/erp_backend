"""
MIS — a person's schedule: what is already planned, whether a new task fits, and moving it when not.

How a task takes time
  * fixed   — start date + start time: from then to its due time that day (without one: the estimate,
              or one hour). Two fixed tasks may not overlap.
  * window  — only dates, or several days: its estimate is placed in the free working hours before the
              deadline, earliest deadline first. Without an estimate it takes no measurable time.
Working hours, break, weekly offs and holidays come from workhours.WorkCalendar.

Organisation Tasks (given by a superior)
  * the person accepts, asks for another time (the superior decides) or lets the system find one;
  * a time found by the system that still finishes on the due date is applied at once and the superior
    is told; a later finish moves the superior's deadline, so it goes to them for approval;
  * every step is a mis_task_reschedules row and a line in the task's history.
"""
from collections import defaultdict, namedtuple
from datetime import datetime, time, timedelta, timezone

from sqlalchemy.orm import joinedload

from app.extensions import db
from app.models.misTask import (
    APP_TZ, OPEN_STATUSES, MisTask, MisTaskMember, MisTaskReschedule, MisTaskSeries, _d, _t,
)
from app.models.user import User
from app.modules.mis.task import service as svc
from app.modules.mis.task import workhours as wh
from app.modules.mis.task.recurring import dates_of
from app.response import res

_Err, _wrap, _uid = svc._Err, svc._wrap, svc._uid
HORIZON_DAYS = 45
DEFAULT_MIN = 60
_FIELDS = ("startDate", "startTime", "dueDate", "dueTime")

# start/end: fixed time (local, naive) · otherwise not_before / due / need (minutes, None = unknown)
Item = namedtuple("Item", "title task series start end not_before due need")


def now_local():
    return datetime.now(APP_TZ).replace(tzinfo=None)


# ─────────────────────────────── time arithmetic ───────────────────────

def _open_hours(cal, d):
    """[(from, to)] working time of that day without the break; [] on a day off."""
    w = cal.window(d)
    if not w:
        return []
    a, b, brk = w[0].replace(tzinfo=None), w[1].replace(tzinfo=None), w[2]
    if not brk:
        return [(a, b)]
    return [(x, y) for x, y in ((a, brk[0].replace(tzinfo=None)), (brk[1].replace(tzinfo=None), b)) if y > x]


def _mins(a, b):
    return max(0.0, (b - a).total_seconds() / 60)


def capacity(cal, d):
    return round(sum(_mins(a, b) for a, b in _open_hours(cal, d)))


def _work_minutes(cal, a, b):
    """Working minutes between two moments; outside working hours the plain length."""
    total, d = 0.0, a.date()
    while d <= b.date():
        total += sum(_mins(max(a, x), min(b, y)) for x, y in _open_hours(cal, d))
        d += timedelta(days=1)
    return total or _mins(a, b)


def _cut(free, a, b):
    """Free list without [a, b)."""
    out = []
    for x, y in free:
        if b <= x or a >= y:
            out.append((x, y))
            continue
        if x < a:
            out.append((x, a))
        if b < y:
            out.append((b, y))
    return out


def _shape(cal, title, start_date, start_time, due_date, due_time, est_hours, worked_seconds=0, task=None, series=None):
    need = max(float(est_hours) * 60 - (worked_seconds or 0) / 60, 0) if est_hours else None
    if start_date and start_time and (due_date is None or due_date == start_date):
        a = datetime.combine(start_date, start_time)
        if due_date and due_time and due_time > start_time:
            b = datetime.combine(due_date, due_time)
        else:
            b = a + timedelta(minutes=need or DEFAULT_MIN)
        return Item(title, task, series, a, b, None, None, None)
    return Item(title, task, series, None, None,
                datetime.combine(start_date, start_time or time.min) if start_date else None,
                datetime.combine(due_date, due_time or time(23, 59)) if due_date else None, need)


def shape_of(cal, t):
    return _shape(cal, t.title, t.start_date, t.start_time, t.due_date, t.due_time, t.estimated_hours,
                  t.worked_seconds, task=t)


# ─────────────────────────────── commitments ───────────────────────────

def commitments(user_ids, cal, exclude_id=None):
    """{user_id: [Item]} — open tasks, team parts whose turn it is, and coming dates of repeating tasks."""
    out, now = defaultdict(list), now_local()
    opts = (joinedload(MisTask.project),)
    q = MisTask.query.options(*opts).filter(
        MisTask.is_deleted.is_(False), MisTask.work_item_type == "Task", MisTask.is_team.is_(False),
        MisTask.status.in_(OPEN_STATUSES), MisTask.owner_user_id.in_(user_ids), MisTask.id != (exclude_id or -1))
    for t in q:
        out[t.owner_user_id].append(shape_of(cal, t))
    for m, t in open_parts(user_ids):
        if t.id == exclude_id or not svc._turn_ok(t, m):
            continue
        # the estimate of a team task is for the whole team, so only its fixed time counts for a member
        out[m.user_id].append(_shape(cal, t.title, t.start_date, t.start_time, t.due_date, t.due_time, None, task=t))
    upto = now.date() + timedelta(days=HORIZON_DAYS)
    for s in MisTaskSeries.query.filter(MisTaskSeries.user_id.in_(user_ids), MisTaskSeries.is_active.is_(True)):
        for d in dates_of(s, upto, cal):
            if d <= (s.generated_to or now.date() - timedelta(days=1)):
                continue
            out[s.user_id].append(_shape(cal, s.title, d, s.start_time, d + timedelta(days=s.due_after_days or 0),
                                         s.due_time, (s.template or {}).get("estimatedHours"), series=(s, d)))
    return out


def open_parts(user_ids):
    return (db.session.query(MisTaskMember, MisTask).join(MisTask, MisTask.id == MisTaskMember.task_id)
            .options(joinedload(MisTask.project))
            .filter(MisTaskMember.user_id.in_(user_ids), MisTaskMember.is_removed.is_(False),
                    MisTaskMember.status.in_(("Pending", "In Progress")), MisTask.is_deleted.is_(False),
                    MisTask.is_team.is_(True), MisTask.status.in_(OPEN_STATUSES)).all())


def place(items, cal, start, days, since=None):
    """Put everything on the calendar from `start`. Returns (free, [(from, to, item)]).
    since: also list fixed tasks from this earlier moment (the part of today already gone)."""
    first = start.date()
    free = [iv for n in range(days + 1) for iv in _open_hours(cal, first + timedelta(days=n))]
    free = _cut(free, datetime.min, start)
    placed = []
    for i in items:
        if i.start and i.end > (since or start):
            placed.append((max(i.start, since or start), i.end, i))
            free = _cut(free, i.start, i.end)
    for i in sorted((i for i in items if not i.start and i.need), key=lambda i: i.due or datetime.max):
        left, taken = i.need, []
        for a, b in free:
            a = max(a, i.not_before) if i.not_before else a
            if b <= a:
                continue
            e = min(b, a + timedelta(minutes=left))
            taken.append((a, e))
            left -= _mins(a, e)
            if left <= 0:
                break
        for a, e in taken:
            free = _cut(free, a, e)
            placed.append((a, e, i))
    return free, placed


# ─────────────────────────────── does it fit? ──────────────────────────

def _name(i, viewer_id):
    """Title of a commitment — hidden from a viewer who may not open that task."""
    if i.series:
        return i.title if i.series[0].user_id == viewer_id else "Repeating task"
    return i.title if svc._can(i.task, viewer_id, "VIEW") else "Another task"


def _clash(i, viewer_id):
    seen = i.task is not None and svc._can(i.task, viewer_id, "VIEW")
    a, b = i.start or i.not_before, i.end or i.due
    return {"taskId": i.task.id if seen else None, "taskCode": i.task.task_code if seen else None,
            "title": _name(i, viewer_id), "from": a.isoformat(timespec="minutes") if a else None,
            "to": b.isoformat(timespec="minutes") if b else None}


def check(user_id, new, viewer_id, cal, others):
    """{ conflict, reason, clashes } for one Item against the person's other commitments."""
    now = now_local()
    if new.start:
        hits = [i for i in others if i.start and new.start < i.end and new.end > i.start]
        if hits:
            return {"conflict": True, "reason": "The time overlaps with work already planned",
                    "clashes": [_clash(i, viewer_id) for i in hits]}
        return {"conflict": False, "reason": None, "clashes": []}
    if not new.need or not new.due:
        return {"conflict": False, "reason": None, "clashes": []}
    frm = max(now, new.not_before or now)
    before = [i for i in others if i.start or (i.due and i.due <= new.due)]     # what must be done by then
    days = min(max((new.due.date() - now.date()).days, 0), HORIZON_DAYS)
    free, placed = place(before, cal, now, days)
    room = sum(_mins(max(a, frm), min(b, new.due)) for a, b in free)
    if room + 1 >= new.need or (new.due.date() - now.date()).days > HORIZON_DAYS:
        return {"conflict": False, "reason": None, "clashes": []}
    hits = {id(i): i for a, b, i in placed if a < new.due and b > frm}
    return {"conflict": True, "clashes": [_clash(i, viewer_id) for i in hits.values()],
            "reason": f"The work needs {new.need / 60:g} h, but only {int(room) / 60:.1f} h "
                      "of working time is free before the deadline"}


def suggest(new, cal, others):
    """First free time for the task as a schedule dict, or None when 45 days are full."""
    now = now_local()
    step = now.replace(second=0, microsecond=0) + timedelta(minutes=(-now.minute) % 15 or 15)
    frm = max(step, new.start or new.not_before or step)
    need = _work_minutes(cal, new.start, new.end) if new.start else (new.need or DEFAULT_MIN)
    must = [i for i in others if i.start or (i.due and new.due and i.due <= new.due)]
    free, placed = place(must, cal, now, (frm.date() - now.date()).days + HORIZON_DAYS)
    free = [(max(a, frm), b) for a, b in free if b > frm]
    fallback = None
    for n in range(len(free)):                              # one stretch, only broken by the lunch break / nights
        left, end = need, None
        for a, b in free[n:]:
            end = min(b, a + timedelta(minutes=left))
            left -= _mins(a, end)
            if left <= 0.01:
                break
        if left > 0.01:
            break
        a0 = free[n][0]
        if not any(x < end and y > a0 for x, y, _ in placed):
            return _as_schedule(a0, end)
        if fallback is None and end.date() > a0.date():     # in pieces over several days
            fallback = _as_schedule(a0, end)
    return fallback


def _as_schedule(a, b):
    if b.second or b.microsecond:
        b = b.replace(second=0, microsecond=0) + timedelta(minutes=1)
    return {"startDate": a.date().isoformat(), "startTime": a.strftime("%H:%M"),
            "dueDate": b.date().isoformat(), "dueTime": b.strftime("%H:%M")}


def schedule_dict(t):
    return {"startDate": _d(t.start_date), "startTime": _t(t.start_time), "dueDate": _d(t.due_date), "dueTime": _t(t.due_time)}


def check_task(t, viewer_id):
    cal = wh.calendar()
    new, others = shape_of(cal, t), commitments([t.owner_user_id], cal, t.id)[t.owner_user_id]
    out = check(t.owner_user_id, new, viewer_id, cal, others)
    if out["conflict"]:
        s = suggest(new, cal, others)
        out["suggestion"] = s
        out["needsApproval"] = bool(s and _later(t, s))
    return out


def _later(t, s):
    """The new time ends after the superior's due date."""
    return t.due_date is not None and s["dueDate"] > t.due_date.isoformat()


@_wrap
def api_check_task(task_id, user_id):
    user_id = _uid(user_id)
    t = svc._get_task(task_id)
    if not svc._can(t, user_id, "VIEW"):
        raise _Err("You do not have access to this task", 403)
    if t.is_team or t.status not in OPEN_STATUSES:
        return res("ok", {"conflict": False, "reason": None, "clashes": []})
    return res("ok", check_task(t, user_id))


@_wrap
def api_check_new(data, user_id):
    """Before assigning: { ownerUserId, projectCode, startDate, startTime, dueDate, dueTime, estimatedHours }."""
    user_id = _uid(user_id)
    try:
        owner_id = int(data.get("ownerUserId") or user_id)
    except (TypeError, ValueError):
        raise _Err("ownerUserId must be a number")
    if not svc._can_assign_to(user_id, owner_id, svc._project(data.get("projectCode"))):
        raise _Err("You can only check people you may assign tasks to", 403)
    probe = MisTask(status="To Do", title="New task")
    with db.session.no_autoflush:
        svc._apply_fields(probe, {k: data[k] for k in (*_FIELDS, "estimatedHours") if k in data})
        cal = wh.calendar()
        try:
            exclude = int(data.get("taskId") or 0)
        except (TypeError, ValueError):
            exclude = 0
        out = check(owner_id, shape_of(cal, probe), user_id, cal, commitments([owner_id], cal, exclude)[owner_id])
    return res("ok", out)


# ─────────────────────────────── accept / reschedule ───────────────────

def _org_task(task_id, user_id):
    """The task, when `user_id` is the person it was given to."""
    t = svc._get_task(task_id)
    if t.category != "org":
        raise _Err("This is not a task given by a superior")
    if t.owner_user_id != user_id:
        raise _Err("Only the person the task was given to can do this", 403)
    svc._require_unlocked(t)
    if t.status not in OPEN_STATUSES:
        raise _Err("This task is cancelled", 409)
    return t


@_wrap
def accept(task_id, user_id):
    user_id = _uid(user_id)
    t = _org_task(task_id, user_id)
    if t.accept_status == "Accepted":
        return res("Already accepted", t.to_dict())
    svc._accept(t, user_id)
    db.session.commit()
    svc._tell(t.giver_id, t, "Task accepted", user_id, "TASK_ACCEPTED")
    return res("Task accepted", t.to_dict())


def _pending(task_id):
    return MisTaskReschedule.query.filter_by(task_id=task_id, status="Pending").first()


def _apply(t, sched):
    svc._apply_fields(t, sched)
    t.accept_status, t.accepted_at = "Accepted", t.accepted_at or datetime.utcnow()


def _text(s):
    def one(d, tm):
        return f"{d[8:10]}-{d[5:7]}-{d[:4]}{' ' + tm if tm else ''}" if d else "—"
    return f"{one(s['startDate'], s['startTime'])} to {one(s['dueDate'], s['dueTime'])}"


@_wrap
def request_reschedule(task_id, data, user_id):
    user_id = _uid(user_id)
    t = _org_task(task_id, user_id)
    if _pending(t.id):
        raise _Err("A request is already waiting for a decision", 409)
    reason = (data.get("reason") or "").strip()[:2000]
    if not reason:
        raise _Err("Say why the time must change")
    old = schedule_dict(t)
    svc._apply_fields(t, {k: data.get(k) for k in _FIELDS})     # only to validate the proposed time
    new = schedule_dict(t)
    svc._apply_fields(t, old)
    if new == old:
        raise _Err("The new time is the same as the present one")
    if not (new["startDate"] or new["dueDate"]):
        raise _Err("Give the new start or due date")
    r = MisTaskReschedule(task_id=t.id, kind="request", requested_by=user_id, reason=reason, old_schedule=old, new_schedule=new)
    db.session.add(r)
    svc._log(t.id, user_id, "RESCHEDULE_REQUESTED", old=_text(old), new=_text(new), comment=reason)
    db.session.commit()
    svc._tell(t.giver_id, t, "Asks for another time", user_id, "RESCHEDULE_REQUESTED", body=f"{_text(new)}. {reason}")
    return res("Request sent", r.to_dict(), 201)


@_wrap
def auto_reschedule(task_id, user_id):
    user_id = _uid(user_id)
    t = _org_task(task_id, user_id)
    if _pending(t.id):
        raise _Err("A request is already waiting for a decision", 409)
    found = check_task(t, user_id)
    if not found["conflict"]:
        raise _Err("This task fits your schedule, so there is nothing to move", 409)
    new = found["suggestion"]
    if not new:
        raise _Err(f"No free time was found in the next {HORIZON_DAYS} days. Ask for another time instead", 409)
    old, ask = schedule_dict(t), found["needsApproval"]
    r = MisTaskReschedule(task_id=t.id, kind="auto", requested_by=user_id, reason=found["reason"], old_schedule=old,
                          new_schedule=new, status="Pending" if ask else "Applied")
    db.session.add(r)
    if ask:
        svc._log(t.id, user_id, "RESCHEDULE_REQUESTED", old=_text(old), new=_text(new),
                 comment=f"{found['reason']}. First free time found by the system")
    else:
        _apply(t, new)
        svc._log(t.id, user_id, "RESCHEDULED", old=_text(old), new=_text(new), comment=f"{found['reason']}. Moved automatically")
    db.session.commit()
    svc._tell(t.giver_id, t, "Asks for another time" if ask else "Moved to a free time", user_id,
              "RESCHEDULE_REQUESTED" if ask else "RESCHEDULED", body=f"{_text(new)}. {found['reason']}")
    return res("The first free time is after the due date, so it was sent for approval" if ask
               else f"Moved to {_text(new)}", {**t.to_dict(), "sentForApproval": ask})


def can_decide(t, user_id, requester_id):
    """Super admin, the person who gave the task, or a superior / manager of its owner."""
    if user_id == requester_id or user_id == t.owner_user_id:
        return False
    return user_id == t.giver_id or svc._covers(svc._scope(user_id, "EDIT"), t)


def decidable(user_id):
    rows = (MisTaskReschedule.query.join(MisTask, MisTask.id == MisTaskReschedule.task_id)
            .filter(MisTaskReschedule.status == "Pending", MisTask.is_deleted.is_(False))
            .order_by(MisTaskReschedule.id.asc()).all())
    return [r for r in rows if can_decide(r.task, user_id, r.requested_by)]


@_wrap
def list_requests(args, user_id):
    """scope=decide (waiting for me) | mine (I asked)."""
    user_id = _uid(user_id)
    if (args.get("scope") or "decide") == "mine":
        rows = (MisTaskReschedule.query.filter_by(requested_by=user_id)
                .order_by(MisTaskReschedule.id.desc()).limit(100).all())
    else:
        rows = decidable(user_id)
    return res("ok", [r.to_dict() for r in rows])


@_wrap
def decide(request_id, data, user_id):
    user_id = _uid(user_id)
    r = MisTaskReschedule.query.filter_by(id=request_id).with_for_update().first()
    if not r or r.task.is_deleted:
        raise _Err("Request not found", 404)
    t = r.task
    if not can_decide(t, user_id, r.requested_by):
        raise _Err("Only the superior who gave the task, or someone above, can decide this", 403)
    if r.status != "Pending":
        raise _Err(f"Already {r.status.lower()}", 409)
    approve, note = data.get("approve"), (data.get("note") or "").strip()[:2000] or None
    if not isinstance(approve, bool):
        raise _Err("approve must be true or false")
    if not approve and not note:
        raise _Err("Give a reason for rejecting")
    svc._require_unlocked(t)
    r.status = "Approved" if approve else "Rejected"
    r.decided_by, r.decided_at, r.decision_note = user_id, datetime.utcnow(), note
    if approve:
        _apply(t, r.new_schedule)
    svc._log(t.id, user_id, "RESCHEDULE_APPROVED" if approve else "RESCHEDULE_REJECTED",
             old=_text(r.old_schedule), new=_text(r.new_schedule), comment=note)
    db.session.commit()
    svc._tell(r.requested_by, t, "New time approved" if approve else "New time not approved", user_id,
              "RESCHEDULE_APPROVED" if approve else "RESCHEDULE_REJECTED",
              body=(_text(r.new_schedule) if approve else "") + (f" {note}" if note else ""))
    return res("New time approved" if approve else "Request rejected", r.to_dict())


def close_requests(t, user_id, note):
    """A waiting request that no longer matters (time changed, reassigned, finished)."""
    for r in MisTaskReschedule.query.filter_by(task_id=t.id, status="Pending"):
        r.status, r.decided_by, r.decided_at, r.decision_note = "Closed", user_id, datetime.utcnow(), note


# ─────────────────────────────── workload of a week ────────────────────

def workload(user_ids, days, can_see):
    """{user_id: [{ date, capacity, minutes, items }]} for the next `days` days, today first.
    can_see(item, user_id) decides whether the title is shown."""
    cal, now = wh.calendar(), now_local()
    all_items = commitments(user_ids, cal)
    start = datetime.combine(now.date(), time.min)
    out = {}
    for uid in user_ids:
        by_day = defaultdict(list)
        for a, b, i in place(all_items[uid], cal, now, HORIZON_DAYS, since=start)[1]:
            d = a.date()
            while d <= b.date() and (d - now.date()).days < days:
                x, y = max(a, datetime.combine(d, time.min)), min(b, datetime.combine(d + timedelta(days=1), time.min))
                if y > x:
                    by_day[d].append((x, y, i))
                d += timedelta(days=1)
        rows = []
        for n in range(days):
            d = now.date() + timedelta(days=n)
            parts = sorted(by_day[d], key=lambda p: p[0])
            rows.append({
                "date": d.isoformat(), "capacity": capacity(cal, d),
                "minutes": round(sum(_mins(x, y) if x.date() != y.date() else _work_minutes(cal, x, y) for x, y, _ in parts)),
                "items": [{"from": x.strftime("%H:%M"), "to": y.strftime("%H:%M"), "fixed": i.start is not None,
                           "taskId": i.task.id if i.task is not None and can_see(i, uid) else None,
                           "title": i.title if can_see(i, uid) else "Other work"} for x, y, i in parts],
            })
        out[uid] = rows
    return out

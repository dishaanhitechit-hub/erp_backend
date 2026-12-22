"""
MIS — Daily Task Report: one person's work of one day as a table
(Type · Site · Task · Qty · Completed qty · Unit · Start · End · Minutes · % done).

  * A person fills and changes only their own report. Seniors (Organization Structure) and holders of
    the view permissions read the reports of the people they may see, task by task (same rules as
    the Self Task page).
  * Times: from the work clock when it ran that day, otherwise typed. Typed times are stored in
    mis_task_day_logs and never reach the clock or the scores.
  * % done = completed qty ÷ job qty. It is typed only when a task has no job qty, and for team parts.
  * % done is kept per day, so an old report shows what was true that day. 100 % = Done: the clock
    stops and the task locks. A task that was never started can be finished here once its
    times are typed.
  * Team tasks: each member reports their own part; the part itself is finished from the task,
    because it needs a note.

A task is on a day's report when it was worked on, reported, created, planned or finished that day.
"""
from collections import defaultdict
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal

from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.employee import Employee
from app.models.misTask import (
    APP_TZ, DEFAULT_PRIORITY, OPEN_STATUSES, MisActivity, MisTask, MisTaskDayLog, MisTaskMember, local_to_utc,
)
from app.models.project import Project
from app.models.user import User
from app.modules.mis.task import service as svc
from app.modules.mis.task import workhours as wh
from app.response import res

_Err, _wrap, _uid = svc._Err, svc._wrap, svc._uid

TYPES_KEY = "mis.task_types"
DEFAULT_TYPES = [{"code": "DOT", "name": ""}, {"code": "GOT", "name": ""}]
_CLOCK_ACTIONS = ("STARTED", "STATUS", "AUTO_PAUSED", "REOPENED")


# ─────────────────────────────── task types ────────────────────────────

def task_types():
    """[{code, name}] — never empty; the first one is the default of a new task."""
    from app.models.issueTracker import AppSetting
    row = db.session.get(AppSetting, TYPES_KEY)
    return (row.value if row and row.value else None) or DEFAULT_TYPES


@_wrap
def save_task_types(data, user_id):
    from app.models.issueTracker import AppSetting
    user_id = _uid(user_id)
    if not wh.can_manage(user_id):
        raise _Err("Only Task Dashboard editors can change the task types", 403)
    out, seen = [], set()
    for x in data.get("types") or []:
        code, name = str(x.get("code") or "").strip().upper(), str(x.get("name") or "").strip()
        if not code:
            continue
        if len(code) > 20 or len(name) > 100:
            raise _Err("A type code can have 20 letters and its name 100")
        if code in seen:
            raise _Err(f"{code} is listed twice")
        seen.add(code)
        out.append({"code": code, "name": name})
    if not out:
        raise _Err("Keep at least one task type")
    row = db.session.get(AppSetting, TYPES_KEY)
    if row is None:
        row = AppSetting(key=TYPES_KEY)
        db.session.add(row)
    row.value, row.updated_by = out, user_id
    db.session.commit()
    return res("Task types saved", out)


# ─────────────────────────────── helpers ───────────────────────────────

def _today():
    return datetime.now(APP_TZ).date()


def _day(v):
    d = svc._date(v, "date") or _today()
    if d > _today():
        raise _Err("The report date cannot be in the future")
    return d


def _bounds(day):
    """That local day as naive UTC [start, end)."""
    return local_to_utc(day, time.min), local_to_utc(day + timedelta(days=1), time.min)


def _local(dt):
    return dt.replace(tzinfo=timezone.utc).astimezone(APP_TZ)


def _hm(t):
    return t.strftime("%H:%M") if t else None


def _minutes(start, end):
    return (end.hour * 60 + end.minute) - (start.hour * 60 + start.minute) if start and end else None


def _clock(tasks, day):
    """{task_id: {start, end (None = still running), minutes}} for tasks whose clock ran that day.
    The runs are read from the timeline; the break is left out of the minutes."""
    ids = [t.id for t in tasks if t.started_at and not t.is_team]
    if not ids:
        return {}
    lo, hi = _bounds(day)
    now, cal = datetime.utcnow(), wh.calendar()
    acts = defaultdict(list)
    for a in (MisActivity.query.filter(MisActivity.entity_type == svc.ENTITY, MisActivity.entity_id.in_(ids),
                                       MisActivity.action.in_(_CLOCK_ACTIONS), MisActivity.created_at < hi)
              .order_by(MisActivity.created_at.asc(), MisActivity.id.asc())):
        acts[a.entity_id].append(a)
    out = {}
    for t in tasks:
        runs, begun = [], None
        for a in acts.get(t.id, ()):
            if a.new_value == "In Progress":
                begun = begun or a.created_at
            elif a.old_value == "In Progress" and begun:
                runs.append((begun, a.created_at))
                begun = None
        live = False
        if begun:                                         # not closed before the day ended
            live = t.run_started_at is not None and now < hi
            runs.append((begun, now if live else hi))
        runs = [(max(s, lo), min(e, hi)) for s, e in runs if e > lo]
        if runs:
            out[t.id] = {"start": _local(runs[0][0]).time(), "end": None if live else _local(runs[-1][1]).time(),
                         "minutes": round(sum(sum(wh.split_seconds(s, e, cal)) for s, e in runs) / 60)}
    return out


# ─────────────────────────────── the report ────────────────────────────

def _dec(v):
    """Two decimals, as the database keeps it."""
    return round(Decimal(str(v)), 2)


def _percent(done, qty):
    """Rounded down, so only a full quantity is 100."""
    return min(int(_dec(done) * 100 / _dec(qty)), 100)


def _standing(tasks, day=None):
    """({key: (% done, completed qty)}, {key: finished?}) — the latest record of each task up to that day.
    key = (task, person) for a team part, (task, None) otherwise, so a reassigned task keeps its figure.
    A 100 counts only while the task is still Done; after a reopen the last figure below 100 is shown again."""
    by_id = {t.id: t for t in tasks}
    now, finished = {}, {}
    if not by_id:
        return now, finished
    q = MisTaskDayLog.query.filter(MisTaskDayLog.task_id.in_(by_id), MisTaskDayLog.progress.isnot(None))
    if day:
        q = q.filter(MisTaskDayLog.log_date <= day)
    for x in q.order_by(MisTaskDayLog.log_date.asc(), MisTaskDayLog.updated_at.asc()):
        t = by_id[x.task_id]
        k = (t.id, x.user_id if t.is_team else None)
        counted = x.done_qty is not None and t.job_qty       # the job qty may have been corrected since
        pct = _percent(x.done_qty, t.job_qty) if counted else x.progress
        finished[k] = pct == 100
        if pct < 100:
            now[k] = (pct, x.done_qty if counted else None)
    return now, finished


def completed_qty(task):
    """What was last entered as completed, or None."""
    x = (MisTaskDayLog.query.filter(MisTaskDayLog.task_id == task.id, MisTaskDayLog.progress.isnot(None))
         .order_by(MisTaskDayLog.log_date.desc(), MisTaskDayLog.updated_at.desc()).first())
    return x.done_qty if x else None


def with_completion(rows, tasks):
    """Add progress (0–100) and doneQty to task dicts of the list / detail."""
    now, _ = _standing([t for t in tasks if not t.is_team])
    for d in rows:
        if d["status"] == "Done":
            d["progress"], d["doneQty"] = 100, d["jobQty"]
        elif d["isTeam"]:
            size = d.get("teamSize")
            d["progress"], d["doneQty"] = _percent(d.get("teamDone") or 0, size) if size else None, None
        else:
            pct, qty = now.get((d["id"], None), (0, None))
            d["progress"], d["doneQty"] = pct, float(qty) if qty is not None else None
    return rows


def _collect(user_ids, day, with_open=False):
    """{user_id: [row]} — everything that belongs on those people's reports of that day."""
    lo, hi = _bounds(day)
    logs = {(x.task_id, x.user_id): x for x in MisTaskDayLog.query.filter(
        MisTaskDayLog.user_id.in_(user_ids), MisTaskDayLog.log_date == day)}
    logged = {tid for tid, _ in logs} or {-1}
    base = MisTask.query.filter(MisTask.is_deleted.is_(False), MisTask.work_item_type == "Task",
                                MisTask.status != "Cancelled")
    planned = or_(MisTask.start_date == day, MisTask.due_date == day,
                  and_(MisTask.start_date <= day, MisTask.due_date >= day))
    conds = [MisTask.id.in_(logged), planned,
             and_(MisTask.started_at < hi, or_(MisTask.completed_at.is_(None), MisTask.completed_at >= lo)),
             and_(MisTask.completed_at >= lo, MisTask.completed_at < hi),
             and_(MisTask.created_at >= lo, MisTask.created_at < hi)]
    if with_open:
        conds.append(MisTask.status.in_(OPEN_STATUSES))
    own = base.filter(MisTask.is_team.is_(False), MisTask.owner_user_id.in_(user_ids), or_(*conds)).all()
    clock = _clock(own, day)

    # finished on an earlier day's sheet but entered today → it belongs to that sheet, not to today's
    told = {tid for (tid,) in db.session.query(MisTaskDayLog.task_id).filter(
        MisTaskDayLog.task_id.in_([t.id for t in own] or [-1]), MisTaskDayLog.log_date < day,
        MisTaskDayLog.progress == 100)}

    def belongs(t):
        if (t.id, t.owner_user_id) in logs or t.id in clock:
            return True
        if t.completed_at and t.completed_at < lo:          # finished on an earlier day
            return False
        if t.completed_at and lo <= t.completed_at < hi:
            return t.id not in told
        if t.start_date and t.due_date:
            return t.start_date <= day <= t.due_date
        if day in (t.start_date, t.due_date):
            return True
        return lo <= t.created_at < hi and not t.start_date

    items = []                                              # (person, task, team part, only pending?)
    for t in own:
        if belongs(t):
            items.append((t.owner_user_id, t, None, False))
        elif with_open and t.status in OPEN_STATUSES:
            items.append((t.owner_user_id, t, None, True))
    parts = (db.session.query(MisTaskMember, MisTask).join(MisTask, MisTask.id == MisTaskMember.task_id)
             .filter(MisTaskMember.user_id.in_(user_ids), MisTaskMember.is_removed.is_(False),
                     MisTask.is_deleted.is_(False), MisTask.is_team.is_(True), MisTask.status != "Cancelled"))
    for m, t in parts:
        worked = m.started_at and m.started_at < hi and (m.completed_at is None or m.completed_at >= lo)
        is_open = with_open and m.status in ("Pending", "In Progress") and svc._turn_ok(t, m)
        reported = bool((t.id, m.user_id) in logs or worked)
        if reported or is_open:
            items.append((m.user_id, t, m, not reported))

    standing, finished = _standing({t for _, t, _, _ in items}, day)     # as it stood at the end of that day

    out = defaultdict(list)
    for uid, t, m, pending in items:
        k = (t.id, uid if m else None)
        done_at = m.completed_at if m else (t.completed_at if t.status == "Done" else None)
        out[uid].append(_row(uid, t, m, clock.get(t.id), logs.get((t.id, uid)), standing.get(k),
                             done=bool(done_at and (done_at < hi or finished.get(k))), pending=pending))
    for rows in out.values():
        rows.sort(key=lambda r: (r["startTime"] is None, r["startTime"] or "", r["taskId"]))
    return out


def _row(uid, t, part, clock, log, standing, done, pending):
    progress, qty = standing or (0, None)
    if done:
        progress, qty = 100, None if part else t.job_qty
    start = clock["start"] if clock else log.start_time if log else None
    end = clock["end"] if clock else log.end_time if log else None
    return {
        "taskId": t.id, "uuid": t.task_uuid, "taskCode": t.task_code, "title": t.title,
        "part": part.part if part else None, "isTeam": bool(t.is_team), "userId": uid,
        "taskType": t.task_type, "siteCode": t.project.project_code if t.project else None,
        "jobQty": float(t.job_qty) if t.job_qty is not None else None, "jobUnit": t.job_unit,
        "doneQty": float(qty) if qty is not None else None,
        "startTime": _hm(start), "endTime": _hm(end),
        "timeSource": "clock" if clock else "typed" if start or end else None,
        "isRunning": bool(clock and clock["end"] is None),
        "minutes": clock["minutes"] if clock else _minutes(start, end),
        "progress": progress, "isDone": done, "status": t.status,
        "isPending": pending,                               # an open task nothing was reported for that day
        "isLocked": t.is_locked or bool(part and part.status in ("Done", "Closed")),
    }


def _effort(rows):
    """Effort Score of a day (0–100): % done of each task weighted by its minutes, rounded down.
    Tasks without time are left out; None when no task has time."""
    timed = [(r["minutes"], r["progress"]) for r in rows if r["minutes"]]
    total = sum(m for m, _ in timed)
    return int(sum(m * p for m, p in timed) / total) if total else None


def _people(user_id):
    """Active users whose reports I may open, me first."""
    scope = svc._scope(user_id, "VIEW")
    q = User.query.filter(or_(User.is_active.is_(True), User.is_active.is_(None), User.id == user_id))
    if scope is not None:
        ids = svc.scope_people(scope) | {user_id}
        q = q.filter(User.id.in_(ids))
    return sorted(q.all(), key=lambda u: (u.id != user_id, (u.username or "").lower()))


@_wrap
def report(args, user_id):
    user_id = _uid(user_id)
    day = _day(args.get("date"))
    want = str(args.get("userId") or user_id)
    people = _people(user_id) if want != str(user_id) else [User.query.get(user_id)]
    if want != "all":
        people = [u for u in people if u and str(u.id) == want]
        if not people:
            raise _Err("You do not have access to this person's report", 403)
    ids = [u.id for u in people]
    with_open = want == str(user_id) and str(args.get("open", "")).lower() in ("1", "true") and day == _today()
    rows = _collect(ids, day, with_open)

    scope = svc._scope(user_id, "VIEW")
    if want != str(user_id):
        rows = {uid: [r for r in rs if uid == user_id or _may_see(r, uid, scope, user_id)] for uid, rs in rows.items()}
    depts = dict(db.session.query(Employee.user_id, Employee.department).filter(Employee.user_id.in_(ids)))
    sheets, empty = [], []
    for u in people:
        rs = rows.get(u.id) or []
        if want == "all" and not rs:
            empty.append(u.username)
            continue
        sheets.append({"userId": u.id, "name": u.username, "empCode": u.emp_code, "department": depts.get(u.id),
                       "rows": rs, "totalMinutes": sum(r["minutes"] or 0 for r in rs),
                       "effortScore": _effort(rs), "canEdit": u.id == user_id})
    return res("ok", {"date": day.isoformat(), "today": _today().isoformat(), "sheets": sheets, "noReport": empty})


def _may_see(row, person_id, scope, viewer_id):
    t = db.session.get(MisTask, row["taskId"])              # already loaded in this session
    if svc._can(t, viewer_id, "VIEW"):
        return True
    # a junior's part of someone else's team task — unless that someone is above me
    return bool(row["isTeam"] and svc.covers_person(scope, person_id, t.project_id)
                and not svc.hidden_by_tree(t, viewer_id))


@_wrap
def meta(user_id):
    """Everything the table's drop-downs need."""
    from app.models.unit import Unit
    from app.modules.mis.common import member_project_ids
    user_id = _uid(user_id)
    q = Project.query.order_by(Project.project_code.asc())
    if not svc._is_super(user_id):
        q = q.filter(Project.id.in_(member_project_ids(user_id) or {-1}))
    units = {u for (u,) in db.session.query(Unit.short_name).distinct() if u}
    return res("ok", {
        "types": task_types(), "canSetTypes": wh.can_manage(user_id),
        "units": sorted(units, key=str.lower),
        "projects": [{"code": p.project_code, "name": p.project_name} for p in q],
        "people": [{"id": u.id, "name": u.username, "empCode": u.emp_code} for u in _people(user_id)],
        "today": _today().isoformat(),
    })


# ─────────────────────────────── changes ───────────────────────────────

def _progress(v):
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise _Err("% done must be a whole number")
    if not 0 <= n <= 100:
        raise _Err("% done must be between 0 and 100")
    return n


def _save(t, user_id, day, data, team=False):
    """Write the day record of a task (no commit) and finish the task at 100 %."""
    log = MisTaskDayLog.query.filter_by(task_id=t.id, user_id=user_id, log_date=day).first()
    if log is None:
        log = MisTaskDayLog(task_id=t.id, user_id=user_id, log_date=day)
        db.session.add(log)
    on_clock = t.id in _clock([t], day)
    if "startTime" in data or "endTime" in data:
        if on_clock:
            raise _Err("The work clock ran for this task that day, so its times come from the clock", 409)
        if "startTime" in data:
            log.start_time = svc._time(data["startTime"], "Start time")
        if "endTime" in data:
            log.end_time = svc._time(data["endTime"], "End time")
        if log.start_time and log.end_time and log.end_time <= log.start_time:
            raise _Err("End time must be after start time")
    if data.get("doneQty") not in (None, ""):
        if team:
            raise _Err("In a team task each member reports the % of their own part")
        if not t.job_qty:
            raise _Err("Enter the job qty first")
        qty = _dec(svc._num(data["doneQty"], "Completed qty"))
        if qty > t.job_qty:
            raise _Err(f"Completed qty cannot be more than the job qty ({float(t.job_qty):g})")
        log.done_qty, pct = qty, _percent(qty, t.job_qty)
    elif data.get("progress") not in (None, ""):
        log.done_qty, pct = None, _progress(data["progress"])
    else:
        return
    if pct < 100:
        log.progress = pct
        return
    if team:
        raise _Err("Finish your part from the task itself — it needs a note of what you did")
    log.progress = 100
    old = t.status
    if old == "To Do":                                      # done without the clock
        if not (log.start_time and log.end_time):
            raise _Err("Type the start and end time first, or press Start on the task")
        svc._accept(t, user_id, "Done in the Daily Task Report")
        svc._close_reschedules(t, user_id, "The task is Done")
        t.status, t.completed_at = "Done", datetime.utcnow()
        t.actual_hours = round(_typed_minutes(t.id, user_id, log) / 60, 2)
    else:
        svc._set_status(t, "Done")
    svc._log(t.id, user_id, "STATUS", old=old, new="Done", comment="100% in the Daily Task Report")


def _typed_minutes(task_id, user_id, log):
    db.session.flush()
    return sum(_minutes(x.start_time, x.end_time) or 0
               for x in MisTaskDayLog.query.filter_by(task_id=task_id, user_id=user_id))


def _commit():
    try:
        db.session.commit()
    except IntegrityError:
        raise _Err("This row was just saved from another window. Refresh and try again.", 409)


@_wrap
def save_row(task_id, data, user_id):
    user_id = _uid(user_id)
    day = _day(data.get("date"))
    t = svc._get_task(task_id)
    part = svc._member_row(t, user_id) if t.is_team else None
    if part is None and (t.is_team or t.owner_user_id != user_id):
        raise _Err("You can fill only your own report", 403)
    svc._require_unlocked(t)
    if part and part.status in ("Done", "Closed"):
        raise _Err("Your part is finished", 409)
    if part and not svc._turn_ok(t, part):
        raise _Err("It is not your turn yet in this team task", 409)
    if t.status == "Cancelled":
        raise _Err("This task is cancelled", 409)
    fields = {k: data[k] for k in ("jobQty", "jobUnit") if k in data}
    if fields:
        if t.is_team:
            raise _Err("Change the job qty from the task itself")
        old = (t.job_qty, t.job_unit)
        svc._apply_fields(t, {**fields, **({"doneQty": 1} if data.get("doneQty") not in (None, "") else {})})
        if (t.job_qty, t.job_unit) != old:
            qty = f"{float(t.job_qty):g}" if t.job_qty else "-"
            svc._log(t.id, user_id, "UPDATED", old="job qty", new=f"{qty} {t.job_unit or ''}".strip())
    if set(data) - {"date", "jobQty", "jobUnit"}:
        _save(t, user_id, day, data, team=t.is_team)
    _commit()
    return res("Saved", {"taskId": t.id, "status": t.status})


@_wrap
def add_row(data, user_id):
    """{ date, title, taskType, projectCode, jobQty, jobUnit, doneQty?, startTime?, endTime?, progress? }"""
    user_id = _uid(user_id)
    day = _day(data.get("date"))
    project = svc._project(data.get("projectCode"))
    if not (data.get("title") or "").strip():
        raise _Err("Task description is required")
    t = MisTask(owner_user_id=user_id, created_by=user_id, is_team=False, project_id=project.id if project else None,
                priority=DEFAULT_PRIORITY, status="To Do", start_date=day)
    svc._apply_fields(t, {k: data[k] for k in ("title", "taskType", "jobQty", "jobUnit") if k in data})
    svc._insert(t, user_id)
    _save(t, user_id, day, {k: data[k] for k in ("startTime", "endTime", "doneQty", "progress") if data.get(k) not in (None, "")})
    _commit()
    return res("Task added", t.to_dict(), 201)

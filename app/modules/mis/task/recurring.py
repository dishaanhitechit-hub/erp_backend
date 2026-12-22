"""
MIS — repeating Solo Tasks.

A series keeps the task's fields (template) and a rule. The task of a date is created ON that date
(scheduler, every half hour, and at once when a series starting today is saved), so the open list
never fills up with future copies. Later dates are shown as "planned" on the dashboard and count
as commitments when a new task is checked for conflicts.

Rule: { type, every, unit, weekdays, dates, skipDaysOff }
    daily      every day                     weekdays   chosen days of every week
    weekly     same weekday as the start     monthly    same day (31 → last day of a short month)
    yearly     same date                     custom     every N day / week / month / year
    dates      exactly the chosen dates
Conditions: start date, optional end date, optional number of times, optional skip of weekly offs / holidays.
(series, date) is unique, so a date is never created twice, however many workers run the job.
"""
import calendar as _cal
import logging
from datetime import date, datetime, timedelta

from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.misTask import APP_TZ, DEFAULT_PRIORITY, MisTask, MisTaskSeries, _d, _t
from app.models.project_role import ProjectUserRole
from app.modules.mis.task import service as svc
from app.modules.mis.task import workhours as wh
from app.response import res

log = logging.getLogger(__name__)
_Err, _wrap, _uid = svc._Err, svc._wrap, svc._uid

TYPES = ("daily", "weekdays", "weekly", "monthly", "yearly", "custom", "dates")
UNITS = ("day", "week", "month", "year")
CATCH_UP_DAYS = 7           # dates missed while the server was down are still created, up to a week back
_TEMPLATE = ("description", "priority", "taskType", "jobQty", "jobUnit", "estimatedHours", "tags", "handoverUserId")
_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def today_local():
    return datetime.now(APP_TZ).date()


# ─────────────────────────────── the rule ──────────────────────────────

def _int(v, field, lo, hi):
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise _Err(f"{field} must be a whole number")
    if not lo <= n <= hi:
        raise _Err(f"{field} must be between {lo} and {hi}")
    return n


def parse_rule(raw):
    raw = raw if isinstance(raw, dict) else {}
    typ = raw.get("type")
    if typ not in TYPES:
        raise _Err("Choose how the task repeats")
    rule = {"type": typ, "skipDaysOff": bool(raw.get("skipDaysOff"))}
    if typ == "custom":
        rule["every"] = _int(raw.get("every"), "Repeat every", 1, 365)
        if raw.get("unit") not in UNITS:
            raise _Err("Repeat unit must be day, week, month or year")
        rule["unit"] = raw["unit"]
    if typ == "weekdays" or (typ == "custom" and rule["unit"] == "week" and raw.get("weekdays")):
        days = raw.get("weekdays")
        if not isinstance(days, list) or not days:
            raise _Err("Pick at least one weekday")
        rule["weekdays"] = sorted({_int(x, "Weekday", 0, 6) for x in days})
    if typ == "dates":
        days = raw.get("dates")
        if not isinstance(days, list) or not days:
            raise _Err("Pick at least one date")
        if len(days) > 366:
            raise _Err("Pick at most 366 dates")
        rule["dates"] = sorted({svc._date(x, "Date").isoformat() for x in days if x})
        if not rule["dates"]:
            raise _Err("Pick at least one date")
    return rule


def _clamped(y, m, d):
    return date(y, m, min(d, _cal.monthrange(y, m)[1]))


def _raw_dates(rule, start, upto):
    typ = rule["type"]
    if typ == "dates":
        for x in rule["dates"]:
            d = date.fromisoformat(x)
            if start <= d <= upto:
                yield d
        return
    unit, every = {"daily": ("day", 1), "weekdays": ("week", 1), "weekly": ("week", 1), "monthly": ("month", 1),
                   "yearly": ("year", 1)}.get(typ) or (rule["unit"], rule["every"])
    if unit == "day":
        d = start
        while d <= upto:
            yield d
            d += timedelta(days=every)
    elif unit == "week":
        days = rule.get("weekdays") or [start.weekday()]
        monday = start - timedelta(days=start.weekday())
        while monday <= upto:
            for w in days:
                d = monday + timedelta(days=w)
                if start <= d <= upto:
                    yield d
            monday += timedelta(weeks=every)
    else:
        step, n = every * (12 if unit == "year" else 1), 0
        while True:
            m = start.month - 1 + n * step
            d = _clamped(start.year + m // 12, m % 12 + 1, start.day)   # always from the start day: 31 → 30 → 31
            if d > upto:
                return
            yield d
            n += 1


def dates_of(s, upto, cal=None):
    """Dates of a series from its start up to `upto` (its own end and count applied)."""
    upto = min(upto, s.end_date) if s.end_date else upto
    skip, n = s.rule.get("skipDaysOff"), 0
    cal = cal or (wh.calendar() if skip else None)
    for d in _raw_dates(s.rule, s.start_date, upto):
        if skip and not cal.is_working(d):
            continue
        n += 1
        if s.max_count and n > s.max_count:
            return
        yield d


def next_date(s, today=None):
    if not s.is_active:
        return None
    today = today or today_local()
    after = max(today - timedelta(days=1), s.generated_to or date.min)
    # a yearly rule needs the long look-ahead; everything else answers in the first steps
    return next((d for d in dates_of(s, _clamped(min(today.year + 5, 9998), 12, 31)) if d > after), None)


def describe(s):
    r, typ = s.rule, s.rule["type"]
    if typ == "daily":
        txt = "Every day"
    elif typ in ("weekdays", "weekly"):
        txt = "Every " + ", ".join(_DAYS[i] for i in r.get("weekdays") or [s.start_date.weekday()])
    elif typ == "monthly":
        txt = f"Every month on day {s.start_date.day}"
    elif typ == "yearly":
        txt = f"Every year on {s.start_date.strftime('%d %b')}"
    elif typ == "dates":
        txt = f"On {len(r['dates'])} chosen date{'s' if len(r['dates']) != 1 else ''}"
    else:
        n = r["every"]
        txt = f"Every {n} {r['unit']}s" if n > 1 else f"Every {r['unit']}"
        if r.get("weekdays"):
            txt += " on " + ", ".join(_DAYS[i] for i in r["weekdays"])
    if r.get("skipDaysOff"):
        txt += ", not on days off"
    if s.end_date and typ != "dates":
        txt += f", until {s.end_date.strftime('%d-%m-%Y')}"
    if s.max_count:
        txt += f", {s.max_count} time{'s' if s.max_count != 1 else ''}"
    return txt


# ─────────────────────────────── create / edit ─────────────────────────

def _fill(s, data, user_id):
    """Validate the whole form into the series (no commit)."""
    start = svc._date(data.get("startDate"), "Start date")
    rule = parse_rule(data.get("repeat"))
    rep = data["repeat"]
    if rule["type"] == "dates":
        start = date.fromisoformat(rule["dates"][0])
    if not start:
        raise _Err("Pick the start date")
    if start < today_local() and start != s.start_date:
        raise _Err("The start date cannot be in the past")
    end = svc._date(rep.get("endDate"), "End date")
    if end and end < start:
        raise _Err("The end date is before the start date")
    s.rule, s.start_date = rule, start
    s.end_date = date.fromisoformat(rule["dates"][-1]) if rule["type"] == "dates" else end
    s.max_count = _int(rep["count"], "Number of times", 1, 1000) if rep.get("count") not in (None, "") else None
    s.due_after_days = _int(data.get("dueAfterDays") or 0, "Deadline days", 0, 365)

    project = svc._project(data.get("projectCode"))
    if project is not None and not svc._is_super(user_id) and not svc._is_member(user_id, project.id):
        raise _Err("You are not a member of that project", 403)
    s.project_id = project.id if project else None

    # the same checks as a normal task
    probe = MisTask(status="To Do", priority=DEFAULT_PRIORITY)
    s.template = {k: data[k] for k in _TEMPLATE if data.get(k) not in (None, "")}
    with db.session.no_autoflush:
        svc._apply_fields(probe, {**s.template, "title": data.get("title"), "startDate": start.isoformat(),
                                  "startTime": data.get("startTime"), "dueTime": data.get("dueTime"),
                                  "dueDate": (start + timedelta(days=s.due_after_days)).isoformat()})
    s.title, s.start_time, s.due_time = probe.title, probe.start_time, probe.due_time


def _out(s, made=None):
    return {
        "id": s.id, "title": s.title, **(s.template or {}),
        "projectCode": s.project.project_code if s.project else None,
        "projectName": s.project.project_name if s.project else None,
        "startDate": _d(s.start_date), "startTime": _t(s.start_time), "dueTime": _t(s.due_time),
        "dueAfterDays": s.due_after_days or 0,
        "repeat": {**s.rule, "endDate": _d(s.end_date) if s.rule["type"] != "dates" else None, "count": s.max_count},
        "text": describe(s), "isActive": bool(s.is_active), "nextDate": _d(next_date(s)), "made": made or 0,
    }


def _mine(series_id, user_id):
    s = db.session.get(MisTaskSeries, series_id)
    if s is None or s.user_id != user_id:
        raise _Err("Repeating task not found", 404)
    return s


@_wrap
def list_series(user_id):
    user_id = _uid(user_id)
    rows = (MisTaskSeries.query.filter_by(user_id=user_id)
            .order_by(MisTaskSeries.is_active.desc(), MisTaskSeries.id.desc()).limit(200).all())
    made = dict(db.session.query(MisTask.series_id, db.func.count()).filter(
        MisTask.series_id.in_([s.id for s in rows] or [-1])).group_by(MisTask.series_id))
    return res("ok", [_out(s, made.get(s.id)) for s in rows])


@_wrap
def preview(data, user_id):
    """The next dates of a rule that is still being typed. Saves nothing."""
    _uid(user_id)
    start = svc._date(data.get("startDate"), "Start date")
    rule = parse_rule(data.get("repeat"))
    rep = data["repeat"]
    if rule["type"] == "dates":
        start = date.fromisoformat(rule["dates"][0])
    if not start:
        raise _Err("Pick the start date")
    end = svc._date(rep.get("endDate"), "End date")
    if end and end < start:
        raise _Err("The end date is before the start date")
    s = MisTaskSeries(rule=rule, start_date=start, end_date=end if rule["type"] != "dates" else None,
                      max_count=_int(rep["count"], "Number of times", 1, 1000) if rep.get("count") not in (None, "") else None)
    ends = bool(s.end_date or s.max_count or rule["type"] == "dates")
    out, total = [], 0
    for d in dates_of(s, _clamped(min(start.year + (50 if ends else 10), 9998), 12, 31)):
        total += 1
        if len(out) < 12:
            out.append(d.isoformat())
        elif not ends or total >= 1000:
            break
    return res("ok", {"text": describe(s), "dates": out, "total": total if ends else None})


@_wrap
def create_series(data, user_id):
    user_id = _uid(user_id)
    s = MisTaskSeries(user_id=user_id, is_active=True)
    _fill(s, data, user_id)
    if next_date(s) is None:
        raise _Err("These settings give no date at all. Check the dates and the end")
    db.session.add(s)
    db.session.commit()
    _generate(s, today_local())
    return res("Repeating task saved", _out(s), 201)


@_wrap
def update_series(series_id, data, user_id):
    """Changes the dates still to come; tasks already created stay as they are."""
    user_id = _uid(user_id)
    s = _mine(series_id, user_id)
    if set(data) == {"isActive"}:
        s.is_active = bool(data["isActive"])
        if s.is_active:
            s.generated_to = max(s.generated_to or date.min, today_local() - timedelta(days=1))   # no catching up
            if next_date(s) is None:
                raise _Err("This repeating task has ended. Edit its dates to continue")
    else:
        _fill(s, data, user_id)
        s.is_active, s.generated_to = True, today_local() - timedelta(days=1)
        if next_date(s) is None:
            raise _Err("These settings give no date at all. Check the dates and the end")
    db.session.commit()
    _generate(s, today_local())
    return res("Saved" if s.is_active else "Stopped. Tasks already created stay", _out(s))


# ─────────────────────────────── the job ───────────────────────────────

def _allowed(s):
    """The person still works here (and in that project)."""
    if s.user is None or s.user.is_active is False:
        return False
    return s.project_id is None or svc._is_super(s.user_id) or db.session.query(ProjectUserRole.id).filter_by(
        user_id=s.user_id, project_id=s.project_id).first() is not None


def _generate(s, today):
    """Create the tasks of one series that are due up to today. Returns how many."""
    if not s.is_active or (s.generated_to and s.generated_to >= today):
        return 0
    made = 0
    lo = max((s.generated_to + timedelta(days=1)) if s.generated_to else s.start_date, today - timedelta(days=CATCH_UP_DAYS))
    if _allowed(s):
        have = {d for (d,) in db.session.query(MisTask.occurrence_date).filter(MisTask.series_id == s.id)}
        for d in dates_of(s, today):
            if d < lo or d in have:
                continue
            t = MisTask(owner_user_id=s.user_id, created_by=s.user_id, is_team=False, project_id=s.project_id,
                        priority=DEFAULT_PRIORITY, status="To Do", series_id=s.id, occurrence_date=d)
            fields = s.template or {}                       # checked when the series was saved
            t.title = s.title
            t.description, t.tags = fields.get("description"), fields.get("tags")
            t.priority, t.task_type = fields.get("priority") or DEFAULT_PRIORITY, fields.get("taskType")
            t.job_qty, t.job_unit = fields.get("jobQty"), fields.get("jobUnit")
            t.estimated_hours = fields.get("estimatedHours")
            t.handover_user_id = fields.get("handoverUserId")
            t.start_date, t.start_time = d, s.start_time
            t.due_date, t.due_time = d + timedelta(days=s.due_after_days or 0), s.due_time
            svc._insert(t, s.user_id)
            made += 1
    s.generated_to = today
    if next_date(s, today) is None:
        s.is_active = False
    try:
        db.session.commit()
    except IntegrityError:                                  # another process was first
        db.session.rollback()
        return 0
    return made


def generate_due(today=None):
    """Scheduler. Returns the number of tasks created."""
    today = today or today_local()
    ids = [i for (i,) in db.session.query(MisTaskSeries.id).filter(
        MisTaskSeries.is_active.is_(True), MisTaskSeries.start_date <= today,
        db.or_(MisTaskSeries.generated_to.is_(None), MisTaskSeries.generated_to < today))]
    made = 0
    for i in ids:
        try:
            made += _generate(db.session.get(MisTaskSeries, i), today)
        except Exception:
            db.session.rollback()
            log.exception("Repeating task %s failed", i)
    return made

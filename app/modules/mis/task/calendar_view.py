"""
MIS — Calendar: everything with a date, for one person.

Read from their own tables (nothing is copied): tasks and team parts, coming dates of repeating tasks,
holidays, leave, chat meetings, Connect To-Do, follow-up steps. Typed here: events, meetings and notices
(MisCalendarEntry).

Who sees whose calendar: me, and superiors for people below them (people._Viewer, task by task).
To-dos, chat meetings and follow-ups are shown only to their owner.
Who sees an entry: its writer, the invited people, everyone of its project, or all users.
Who may write for others
  * people   anyone; in a project only people of that project
  * project  super admin, <notice>.EDIT or <self_task_all>.EDIT there, or someone with people below them there
  * all      super admin
"""
import logging
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import joinedload

from app.extensions import db
from app.models.misTask import (
    APP_TZ, CALENDAR_AUDIENCES, CALENDAR_KINDS, OPEN_STATUSES, MisCalendarEntry, MisCalendarGuest, MisTask,
    MisTaskMember, MisTaskSeries, _d, _t, local_to_utc,
)
from app.models.project import Project
from app.models.user import User
from app.modules.mis import common
from app.modules.mis.task import people as ppl
from app.modules.mis.task import recurring as rec
from app.modules.mis.task import service as svc
from app.modules.mis.task import workhours as wh
from app.response import res

log = logging.getLogger(__name__)
_Err, _wrap, _uid = svc._Err, svc._wrap, svc._uid
MAX_DAYS = 62
MAX_LENGTH = 366                    # days one entry may last
_ACTIVE = or_(User.is_active.is_(True), User.is_active.is_(None))


def _item(typ, key, title, start, end=None, **more):
    return {"type": typ, "key": key, "title": title, "startDate": _d(start), "endDate": _d(end or start),
            "startTime": None, "endTime": None, **more}


def _code(row):
    return row.project.project_code if row.project else None


# ─────────────────────────────── tasks ─────────────────────────────────

def _tasks(person_id, viewer, project, lo, hi, today):
    first, last = func.coalesce(MisTask.start_date, MisTask.due_date), func.coalesce(MisTask.due_date, MisTask.start_date)
    base = [MisTask.is_deleted.is_(False), MisTask.work_item_type == "Task", MisTask.status != "Cancelled",
            first <= hi, last >= lo]
    if project is not False:
        base.append(MisTask.project_id == project.id if project is not None else MisTask.project_id.is_(None))
    opts = (joinedload(MisTask.project), joinedload(MisTask.creator), joinedload(MisTask.assigner))
    rows = [(t, None) for t in MisTask.query.options(*opts).filter(
        *base, MisTask.is_team.is_(False), MisTask.owner_user_id == person_id)]
    rows += [(t, m) for m, t in db.session.query(MisTaskMember, MisTask).join(MisTask, MisTask.id == MisTaskMember.task_id)
             .options(*opts).filter(*base, MisTask.is_team.is_(True), MisTaskMember.user_id == person_id,
                                    MisTaskMember.is_removed.is_(False), MisTaskMember.status != "Closed")]
    out = []
    for t, m in rows:
        if not viewer.sees(t, person_id):
            continue
        status = m.status if m else t.status
        a, b = t.start_date or t.due_date, t.due_date or t.start_date
        if status != "Done" and m and not svc._turn_ok(t, m):
            status = "Waiting"
        out.append(_item(
            "task", f"t{t.id}-{m.id if m else 0}", t.title, a, b, taskId=t.id, taskCode=t.task_code, part=m.part if m else None,
            startTime=_t(t.start_time) if t.start_date else None, endTime=_t(t.due_time) if t.due_date else None,
            category=t.category, status=status, projectCode=_code(t), repeats=t.series_id is not None,
            estimatedHours=float(t.estimated_hours) if t.estimated_hours is not None and not m else None,
            overdue=status != "Done" and t.is_overdue(today), toAccept=t.accept_status == "Pending" and status in OPEN_STATUSES,
            byName=(t.assigner or t.creator).username if t.category != "solo" and (t.assigner or t.creator) else None))
    return out


def _planned(person_id, viewer, project, lo, hi, today):
    """Coming dates of repeating tasks; past and present ones are real tasks already."""
    out, cal = [], wh.calendar()
    for s in MisTaskSeries.query.filter_by(user_id=person_id, is_active=True).options(joinedload(MisTaskSeries.project)):
        if not viewer.sees_series(s) or (project is not False and s.project_id != (project.id if project else None)):
            continue
        after = max(s.generated_to or date.min, today - timedelta(days=1))
        for d in rec.dates_of(s, hi, cal):
            end = d + timedelta(days=s.due_after_days or 0)
            if d > after and end >= lo:
                out.append(_item("planned", f"s{s.id}-{d}", s.title, d, end, startTime=_t(s.start_time), endTime=_t(s.due_time),
                                 category="solo", status="Planned", projectCode=_code(s), repeats=True, repeatText=rec.describe(s),
                                 estimatedHours=(s.template or {}).get("estimatedHours")))
    return out


# ─────────────────────────────── the other sources ─────────────────────

def _holidays(lo, hi):
    from app.models.hr_time import HrHoliday
    return [_item("holiday", f"h{h.id}", h.name, h.holiday_date, note=h.holiday_type) for h in
            HrHoliday.query.filter(HrHoliday.holiday_date.between(lo, hi))]


def _leave(person_id, is_me, lo, hi):
    from app.models.employee import Employee
    from app.models.hr_time import HrLeaveRequest
    rows = HrLeaveRequest.query.join(Employee, Employee.id == HrLeaveRequest.employee_id).filter(
        Employee.user_id == person_id, HrLeaveRequest.from_date <= hi, HrLeaveRequest.to_date >= lo,
        HrLeaveRequest.status.in_(("Approved", "Pending") if is_me else ("Approved",)))
    return [_item("leave", f"l{r.id}", (r.leave_type.name if is_me and r.leave_type else "On leave"), r.from_date, r.to_date,
                  status=r.status, note=r.half_day) for r in rows]


def _local(dt):
    """Stored UTC (naive or aware) → local naive."""
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(APP_TZ).replace(tzinfo=None)


def _todos(user_id, lo, hi):
    from app.models.connectTodo import ConnectTodo
    rows = ConnectTodo.query.filter(
        ConnectTodo.user_id == user_id, ConnectTodo.is_deleted.is_(False), ConnectTodo.status != "CANCELLED",
        ConnectTodo.remind_at >= local_to_utc(lo, time.min), ConnectTodo.remind_at < local_to_utc(hi + timedelta(days=1), time.min))
    out = []
    for r in rows:
        at = _local(r.remind_at)
        out.append(_item("todo", f"c{r.id}", f"Connect: {r.contact_name}", at.date(), startTime=_t(at), details=r.description,
                         status="Done" if r.status == "DONE" else "Open", link="/task-management/connect-todo"))
    return out


def _followups(user_id, project, lo, hi):
    from app.models.misFollowup import MisFollowup, MisFollowupStep
    q = (db.session.query(MisFollowupStep, MisFollowup).join(MisFollowup, MisFollowup.id == MisFollowupStep.followup_id)
         .options(joinedload(MisFollowup.project))
         .filter(MisFollowup.is_deleted.is_(False), MisFollowupStep.assignee_user_id == user_id,
                 MisFollowupStep.due_date.between(lo, hi), MisFollowupStep.status.in_(("Pending", "In Progress", "Done"))))
    if project is not False:
        q = q.filter(MisFollowup.project_id == project.id if project is not None else MisFollowup.project_id.is_(None))
    return [_item("followup", f"f{s.id}", f.title, s.due_date, status=s.status, details=s.instruction, projectCode=_code(f),
                  note=f.fu_code, link="/task-management/task-tracker") for s, f in q]


def _chat_meetings(user_id, lo, hi):
    from app.models.communication_models import CommMeeting, CommMeetingParticipant
    a = datetime.combine(lo, time.min, tzinfo=APP_TZ)
    b = datetime.combine(hi + timedelta(days=1), time.min, tzinfo=APP_TZ)
    invited = db.session.query(CommMeetingParticipant.meeting_id).filter(
        CommMeetingParticipant.user_id == user_id, CommMeetingParticipant.invite_status != "declined")
    out = []
    for m in CommMeeting.query.filter(CommMeeting.scheduled_at >= a, CommMeeting.scheduled_at < b,
                                      or_(CommMeeting.host_id == user_id, CommMeeting.id.in_(invited))):
        at = _local(m.scheduled_at)
        out.append(_item("entry", f"m{m.id}", m.name, at.date(), startTime=_t(at), kind="Meeting", details=m.description,
                         byName=m.host.username if m.host else None))
    return out


# ─────────────────────────────── entries ───────────────────────────────

def _reaches(user_id):
    """SQL: entries this user gets to see."""
    if svc._is_super(user_id):
        shared = MisCalendarEntry.audience.in_(("all", "project"))
    else:
        shared = or_(MisCalendarEntry.audience == "all", and_(
            MisCalendarEntry.audience == "project", MisCalendarEntry.project_id.in_(common.member_project_ids(user_id) or {-1})))
    return or_(MisCalendarEntry.created_by == user_id, shared, and_(
        MisCalendarEntry.audience == "people", MisCalendarEntry.id.in_(
            db.session.query(MisCalendarGuest.entry_id).filter(MisCalendarGuest.user_id == user_id))))


def _starts(e, upto):
    """First days of every occurrence up to a date."""
    if not e.rule:
        return [e.start_date] if e.start_date <= upto else []
    s = SimpleNamespace(rule=e.rule, start_date=e.start_date, end_date=e.repeat_until, max_count=e.max_count)
    skipped = set(e.skipped or ())
    return [d for d in rec.dates_of(s, upto, wh.calendar()) if d.isoformat() not in skipped]


def _may_change(e, user_id):
    return e.created_by == user_id or svc._is_super(user_id)


def _entry_item(e, d, user_id):
    return _item("entry", f"e{e.id}-{d}", e.title, d, d + (e.end_date - e.start_date), entryId=e.id, kind=e.kind,
                 startTime=_t(e.start_time), endTime=_t(e.end_time), details=e.details, place=e.place, projectCode=_code(e),
                 audience=e.audience, repeats=bool(e.rule), repeatText=_repeat_text(e), canEdit=_may_change(e, user_id),
                 byName=e.creator.username if e.creator else None,
                 guests=[{"id": g.user_id, "name": g.user.username} for g in e.guests if g.user])


def _repeat_text(e):
    return rec.describe(SimpleNamespace(rule=e.rule, start_date=e.start_date, end_date=e.repeat_until,
                                        max_count=e.max_count)) if e.rule else None


def _entries(person_id, viewer_id, project, lo, hi):
    q = MisCalendarEntry.query.options(joinedload(MisCalendarEntry.project), joinedload(MisCalendarEntry.creator)).filter(
        MisCalendarEntry.is_cancelled.is_(False), MisCalendarEntry.start_date <= hi, _reaches(person_id),
        or_(MisCalendarEntry.rule.isnot(None), MisCalendarEntry.end_date >= lo))
    if person_id != viewer_id:                              # nothing the viewer is not part of
        q = q.filter(_reaches(viewer_id))
    if project is not False:                                # company-wide ones stay visible under every project
        q = q.filter(or_(MisCalendarEntry.audience == "all", MisCalendarEntry.project_id == project.id
                         if project is not None else MisCalendarEntry.project_id.is_(None)))
    out = []
    for e in q:
        length = e.end_date - e.start_date
        out += [_entry_item(e, d, viewer_id) for d in _starts(e, hi) if d + length >= lo]
    return out


def _post_projects(user_id):
    """Projects whose people I may write a project-wide entry for."""
    q = Project.query.order_by(Project.project_code)
    if svc._is_super(user_id):
        return q.all()
    scope = svc._scope(user_id, "EDIT")
    ids = {p for p in common.member_project_ids(user_id)
           if p in scope["projects"] or scope["tree"].below.get(p) or common.has_perm(user_id, p, "notice", "EDIT")}
    return q.filter(Project.id.in_(ids)).all() if ids else []


# ─────────────────────────────── the calendar ──────────────────────────

@_wrap
def show(args, user_id):
    user_id = _uid(user_id)
    lo, hi = svc._date(args.get("from"), "From"), svc._date(args.get("to"), "To")
    if not lo or not hi or hi < lo or (hi - lo).days >= MAX_DAYS:
        raise _Err(f"Choose a period of 1 to {MAX_DAYS} days")
    try:
        person_id = int(args.get("userId") or user_id)
    except ValueError:
        raise _Err("userId must be a number")
    viewer, is_me = ppl._Viewer(user_id), person_id == user_id
    person = db.session.get(User, person_id)
    if person is None or (not is_me and person_id not in {u.id for u in viewer.people()}):
        raise _Err("You do not have access to this person's calendar", 403)
    project, today = ppl._project_arg(args.get("projectCode")), rec.today_local()

    items = (_tasks(person_id, viewer, project, lo, hi, today) + _planned(person_id, viewer, project, lo, hi, today)
             + _entries(person_id, user_id, project, lo, hi) + _holidays(lo, hi) + _leave(person_id, is_me, lo, hi))
    if is_me:
        items += _followups(user_id, project, lo, hi)
        if project is False:
            items += _todos(user_id, lo, hi) + _chat_meetings(user_id, lo, hi)
    items.sort(key=lambda i: (i["startDate"], i["startTime"] or "", i["title"].lower()))

    cal = wh.calendar()
    undated = MisTask.query.filter(
        MisTask.is_deleted.is_(False), MisTask.work_item_type == "Task", MisTask.is_team.is_(False),
        MisTask.owner_user_id == person_id, MisTask.status.in_(OPEN_STATUSES),
        MisTask.start_date.is_(None), MisTask.due_date.is_(None)).count() if is_me else 0
    return res("ok", {
        "today": today.isoformat(), "person": {"id": person.id, "name": person.username, "isMe": is_me}, "items": items,
        "daysOff": [_d(d) for d in (lo + timedelta(days=n) for n in range((hi - lo).days + 1)) if not cal.is_working(d)],
        "hours": {"start": cal.settings["start"], "end": cal.settings["end"]}, "undated": undated,
        "canPost": {"all": svc._is_super(user_id),
                    "projects": [{"code": p.project_code, "name": p.project_name} for p in _post_projects(user_id)]},
    })


# ─────────────────────────────── writing entries ───────────────────────

def _text(v, field, limit, required=False):
    v = str(v or "").strip()
    if required and not v:
        raise _Err(f"{field} is required")
    if len(v) > limit:
        raise _Err(f"{field} can be at most {limit} characters")
    return v or None


def _fill(e, data, user_id):
    e.kind = data.get("kind")
    if e.kind not in CALENDAR_KINDS:
        raise _Err("Choose event, meeting or notice")
    e.title = _text(data.get("title"), "Title", 200, True)
    e.details, e.place = _text(data.get("details"), "Details", 5000), _text(data.get("place"), "Place", 200)

    start = svc._date(data.get("startDate"), "Start date")
    rep, rule = data.get("repeat") or {}, None
    if rep.get("type"):
        rule = rec.parse_rule(rep)
        if rule["type"] == "dates":
            first = date.fromisoformat(rule["dates"][0])
            data = {**data, "endDate": None} if start != first else data
            start = first
    if not start:
        raise _Err("Pick the start date")
    end = svc._date(data.get("endDate"), "End date") or start
    if end < start:
        raise _Err("The end date is before the start date")
    if (end - start).days >= MAX_LENGTH:
        raise _Err("An entry can last at most one year")
    a, b = svc._time(data.get("startTime"), "Start time"), svc._time(data.get("endTime"), "End time")
    if b and not a:
        raise _Err("Pick a start time for the end time")
    if a and b and start == end and b <= a:
        raise _Err("The end time must be after the start time")
    if e.kind == "Meeting" and not a:
        raise _Err("Pick the time of the meeting")
    until = svc._date(rep.get("endDate"), "Repeat until") if rule and rule["type"] != "dates" else None
    if until and until < start:
        raise _Err("The repeat ends before the start date")
    e.start_date, e.end_date, e.start_time, e.end_time = start, end, a, b
    e.rule, e.repeat_until = rule, until
    e.max_count = rec._int(rep["count"], "Number of times", 1, 1000) if rule and rep.get("count") not in (None, "") else None
    if rule and not _starts(e, rec._clamped(min(start.year + 5, 9998), 12, 31)):
        raise _Err("These settings give no date at all. Check the dates and the end")

    e.audience = data.get("audience") or "me"
    if e.audience not in CALENDAR_AUDIENCES:
        raise _Err("Choose who can see it")
    project = svc._project(data.get("projectCode"))
    if e.audience == "all":
        project = None
        if not svc._is_super(user_id):
            raise _Err("Only the super admin can write to everyone", 403)
    elif e.audience == "project":
        if project is None:
            raise _Err("Choose the project")
        if project.id not in {p.id for p in _post_projects(user_id)}:
            raise _Err("You may not write to everyone in that project", 403)
    elif project is not None and not svc._is_super(user_id) and not svc._is_member(user_id, project.id):
        raise _Err("You are not a member of that project", 403)
    e.project_id = project.id if project else None

    ids = set()
    if e.audience == "people":
        raw = data.get("guests")
        if not isinstance(raw, list) or not raw or len(raw) > 200:
            raise _Err("Choose 1 to 200 people")
        ids = {rec._int(x, "Person", 1, 2 ** 31 - 1) for x in raw} - {e.created_by}
        found = {u for (u,) in db.session.query(User.id).filter(User.id.in_(ids or {-1}), _ACTIVE)}
        if not ids or found != ids:
            raise _Err("Choose at least one active person besides yourself")
        if project is not None and not ids <= common.project_member_ids(project.id):
            raise _Err("Everyone invited must be a member of that project")
    have = {g.user_id: g for g in e.guests}
    e.guests = [have.get(i) or MisCalendarGuest(user_id=i) for i in sorted(ids)]


def _people_of(e):
    """Everyone an entry is shown to, without its writer."""
    if e.audience == "people":
        ids = {g.user_id for g in e.guests}
    elif e.audience == "project":
        ids = common.project_member_ids(e.project_id)
    elif e.audience == "all":
        ids = None
    else:
        return set()
    q = db.session.query(User.id).filter(_ACTIVE)
    return {u for (u,) in (q if ids is None else q.filter(User.id.in_(ids or {-1})))} - {e.created_by}


def _when(e, d):
    txt = d.strftime("%d-%m-%Y")
    if e.end_date > e.start_date:
        txt += " to " + (d + (e.end_date - e.start_date)).strftime("%d-%m-%Y")
    if e.start_time:
        txt += f", {_t(e.start_time)}" + (f" to {_t(e.end_time)}" if e.end_time else "")
    return txt


def _announce(e, user_ids, what, actor_id, d=None):
    """Screen and phone notification to many people at once. Call after the commit. Never raises."""
    ids = sorted(set(user_ids) - {actor_id})
    if not ids:
        return
    try:
        import json
        from app.models.communication_models import CommNotification
        from app.modules.communication.chatting.push_service import notify_users
        actor = db.session.get(User, actor_id)
        d = d or next((x for x in _starts(e, rec.today_local() + timedelta(days=366)) if x >= rec.today_local()), e.start_date)
        title = f"{e.kind} {what} · {actor.username if actor else 'ERP'}"[:200]
        body = f"{e.title}\n{_when(e, d)}" + (f" · {e.place}" if e.place else "")
        data = json.dumps({"entryId": e.id, "event": "CALENDAR", "link": f"/task-management/todo?calendar={d.isoformat()}"})
        db.session.add_all([CommNotification(user_id=u, notification_type="mis_calendar", title=title, body=body, data=data)
                            for u in ids])
        db.session.commit()
        notify_users(ids, title, body, kind="mis_calendar")
    except Exception:
        db.session.rollback()
        log.warning("Calendar notification failed for %s", e.id, exc_info=True)


def _form(e, user_id):
    return {**_entry_item(e, e.start_date, user_id), "id": e.id,
            "repeat": {**e.rule, "endDate": _d(e.repeat_until), "count": e.max_count} if e.rule else None}


def _entry(entry_id, user_id, change=False):
    e = MisCalendarEntry.query.filter(MisCalendarEntry.id == entry_id, MisCalendarEntry.is_cancelled.is_(False),
                                      _reaches(user_id)).first()
    if e is None:
        raise _Err("This calendar entry was not found", 404)
    if change and not _may_change(e, user_id):
        raise _Err("Only the person who wrote it can change it", 403)
    return e


@_wrap
def get_entry(entry_id, user_id):
    user_id = _uid(user_id)
    return res("ok", _form(_entry(entry_id, user_id), user_id))


@_wrap
def create_entry(data, user_id):
    user_id = _uid(user_id)
    e = MisCalendarEntry(created_by=user_id)
    _fill(e, data, user_id)
    db.session.add(e)
    db.session.commit()
    _announce(e, _people_of(e), "added", user_id)
    return res(f"{e.kind} saved", _form(e, user_id), 201)


@_wrap
def update_entry(entry_id, data, user_id):
    """Changes the whole entry (every date of a repeating one)."""
    user_id = _uid(user_id)
    e = _entry(entry_id, user_id, change=True)
    before = _people_of(e)
    _fill(e, data, user_id)
    db.session.commit()
    now = _people_of(e)
    _announce(e, now & before, "changed", user_id)
    _announce(e, now - before, "added", user_id)
    _announce(e, before - now, "no longer for you", user_id)
    return res("Saved", _form(e, user_id))


@_wrap
def cancel_entry(entry_id, args, user_id):
    user_id = _uid(user_id)
    e = _entry(entry_id, user_id, change=True)
    d = svc._date(args.get("date"), "Date")
    if d and e.rule:
        if d not in _starts(e, d):
            raise _Err("It does not take place on that date")
        e.skipped = sorted({*(e.skipped or ()), d.isoformat()})
    else:
        e.is_cancelled = True
    db.session.commit()
    if (d if d and e.rule else e.repeat_until or (date.max if e.rule else e.end_date)) >= rec.today_local():
        _announce(e, _people_of(e), "cancelled", user_id, d if e.rule else None)
    return res("Cancelled", [])

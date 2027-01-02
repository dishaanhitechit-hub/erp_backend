"""
MIS — task dashboards.

  person_dashboard  one person: overdue / today / upcoming / no date / completed + the week's workload.
                    Everyone opens their own; a superior opens those of people below them.
  person_days       the same person's tasks of a period (calendar view): scheduled, added or finished in it.
  people_overview   a superior's people: pending, delayed, completed per person, project and team.

Who sees whom is decided only by service._scope (Organization Structure + project permissions). Every task
is checked again on its own, so another project's work stays hidden even inside a person's dashboard.
"""
from collections import defaultdict
from datetime import datetime, time, timedelta, timezone

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import joinedload

from app.extensions import db
from app.models.misTask import (
    APP_TZ, OPEN_STATUSES, MisActivity, MisTask, MisTaskMember, MisTaskSeries, _d, _t, local_to_utc,
)
from app.models.og_team import Team
from app.models.project_role import ProjectUserRole
from app.models.user import User
from app.modules.mis.task import schedule as sch
from app.modules.mis.task import service as svc
from app.modules.mis.task.recurring import dates_of, today_local
from app.response import res

_Err, _wrap, _uid = svc._Err, svc._wrap, svc._uid
UPCOMING_DAYS = 14
DONE_DAYS = 7
WEEK = 7
MAX_DAYS = 62


# ─────────────────────────────── whose work ────────────────────────────

class _Viewer:
    def __init__(self, user_id):
        self.id, self.scope = user_id, svc._scope(user_id, "VIEW")

    def people(self):
        """Active users whose dashboards I may open (without me)."""
        q = User.query.filter(or_(User.is_active.is_(True), User.is_active.is_(None)), User.id != self.id)
        if self.scope is not None:
            q = q.filter(User.id.in_(svc.scope_people(self.scope) or {-1}))
        return q.order_by(User.username.asc()).all()

    def sees(self, task, person_id):
        """May I see this task as part of `person_id`'s work?"""
        if person_id == self.id or svc._can(task, self.id, "VIEW"):
            return True
        return bool(task.is_team and svc.covers_person(self.scope, person_id, task.project_id)
                    and not svc.hidden_by_tree(task, self.id))

    def sees_series(self, s):
        return s.user_id == self.id or svc.covers_person(self.scope, s.user_id, s.project_id)


def _work(user_ids, project, since):
    """[(person_id, task, team part or None)] — everything open, and what was finished since then."""
    own = MisTask.query.options(joinedload(MisTask.project), joinedload(MisTask.creator), joinedload(MisTask.assigner)).filter(
        MisTask.is_deleted.is_(False), MisTask.work_item_type == "Task", MisTask.is_team.is_(False),
        MisTask.owner_user_id.in_(user_ids),
        or_(MisTask.status.in_(OPEN_STATUSES), and_(MisTask.status == "Done", MisTask.completed_at >= since)))
    parts = (db.session.query(MisTaskMember, MisTask).join(MisTask, MisTask.id == MisTaskMember.task_id)
             .options(joinedload(MisTask.project), joinedload(MisTask.creator))
             .filter(MisTaskMember.user_id.in_(user_ids), MisTaskMember.is_removed.is_(False),
                     MisTask.is_deleted.is_(False), MisTask.is_team.is_(True), MisTask.status != "Cancelled",
                     or_(and_(MisTaskMember.status.in_(("Pending", "In Progress")), MisTask.status.in_(OPEN_STATUSES)),
                         and_(MisTaskMember.status == "Done", MisTaskMember.completed_at >= since))))
    if project is not False:
        pid = project.id if project is not None else None
        own = own.filter(MisTask.project_id == pid if pid else MisTask.project_id.is_(None))
        parts = parts.filter(MisTask.project_id == pid if pid else MisTask.project_id.is_(None))
    return [(t.owner_user_id, t, None) for t in own] + [(m.user_id, t, m) for m, t in parts]


def _project_arg(code):
    """False = every project · None = company level · a Project."""
    if not code:
        return False
    return None if code.lower() == "company" else svc._project(code)


def _bucket(t, part, today):
    if (part.status if part else t.status) == "Done":
        return "completed"
    if t.is_overdue(today):
        return "overdue"
    if part and not svc._turn_ok(t, part):
        return "waiting"
    if not t.start_date and not t.due_date:
        return "today" if (part.status if part else t.status) == "In Progress" else "noDate"
    if t.start_date and t.start_date > today or not t.start_date and t.due_date > today:
        return "upcoming"
    return "today"


# ─────────────────────────────── one person ────────────────────────────

def _local_day(at):
    """Stored UTC → the local date."""
    return at.replace(tzinfo=timezone.utc).astimezone(APP_TZ).date() if at else None


def _given(task_ids):
    """{task_id: when it was last given to its owner (UTC)} — only tasks given by somebody."""
    return dict(db.session.query(MisActivity.entity_id, func.max(MisActivity.created_at)).filter(
        MisActivity.entity_type == svc.ENTITY, MisActivity.action == "ASSIGNED", MisActivity.entity_id.in_(task_ids),
    ).group_by(MisActivity.entity_id)) if task_ids else {}


def _added(t, part, given):
    """When the work came to this person. The first member of a chain made by Assign Next had it before."""
    if part and not (part.user_id == t.owner_user_id == part.added_by):
        return part.added_at
    return given.get(t.id) or t.created_at


def _person_rows(work, person_id, viewer, today):
    """[(row, task, part)] of the tasks the viewer may see."""
    work = [(t, part) for _, t, part in work if viewer.sees(t, person_id)]
    given, out = _given([t.id for t, _ in work]), []
    for t, part in work:
        d = _row(t, part)
        d["addedOn"] = _d(_local_day(_added(t, part, given)))
        d["completedOn"] = _d(_local_day(part.completed_at if part else t.completed_at)) if d["status"] == "Done" else None
        d["isOverdue"] = d["status"] != "Done" and t.is_overdue(today)
        d["myPartWaiting"] = bool(part) and not svc._turn_ok(t, part)
        if d["myPartWaiting"]:
            now_with = svc._current_part(t)
            d["withName"] = now_with.user.username if now_with and now_with.user else None
        out.append((d, t, part))
    return out


def _row(t, part):
    return {
        "id": t.id, "taskCode": t.task_code, "title": t.title, "part": part.part if part else None,
        "description": t.description, "taskType": t.task_type, "ownerUserId": t.owner_user_id,
        "projectName": t.project.project_name if t.project else None,
        "startedAt": _d(part.started_at if part else t.started_at),
        "category": t.category, "status": part.status if part else t.status,
        "projectCode": t.project.project_code if t.project else None,
        "assignedByName": (t.assigner or t.creator).username if t.category != "solo" and (t.assigner or t.creator) else None,
        "acceptStatus": t.accept_status, "priority": t.priority,
        "startDate": _d(t.start_date), "startTime": _t(t.start_time), "dueDate": _d(t.due_date), "dueTime": _t(t.due_time),
        "completedAt": _d(part.completed_at if part else t.completed_at),
        "jobQty": float(t.job_qty) if t.job_qty is not None else None, "isTeam": bool(t.is_team),
        "isRunning": t.run_started_at is not None, "seriesId": t.series_id,
        "isSequential": bool(t.is_sequential), "isLocked": t.is_locked, "taskStatus": t.status,
        "myPartId": part.id if part else None, "myPartStatus": part.status if part else None,      # of the person shown
    }


def _planned(person_id, project, viewer, today, upto=None):
    """Coming dates of repeating tasks (no task exists yet)."""
    upto = upto or today + timedelta(days=UPCOMING_DAYS)
    out = []
    for s in MisTaskSeries.query.filter_by(user_id=person_id, is_active=True):
        if not viewer.sees_series(s) or (project is not False and s.project_id != (project.id if project else None)):
            continue
        for d in dates_of(s, upto):
            if d > today:
                out.append({"id": None, "seriesId": s.id, "title": s.title, "category": "solo", "status": "Planned",
                            "projectCode": s.project.project_code if s.project else None, "planned": True,
                            "projectName": s.project.project_name if s.project else None, "priority": (s.template or {}).get("priority"),
                            "taskType": (s.template or {}).get("taskType"), "description": (s.template or {}).get("description"),
                            "startDate": _d(d), "startTime": _t(s.start_time),
                            "dueDate": _d(d + timedelta(days=s.due_after_days or 0)), "dueTime": _t(s.due_time)})
    return out


def _whose(args, user_id):
    """(viewer, person) of ?userId=; empty = me."""
    try:
        person_id = int(args.get("userId") or user_id)
    except ValueError:
        raise _Err("userId must be a number")
    viewer = _Viewer(user_id)
    person = db.session.get(User, person_id)
    if person is None or (person_id != user_id and person_id not in {u.id for u in viewer.people()}):
        raise _Err("You do not have access to this person's dashboard", 403)
    return viewer, person


@_wrap
def person_dashboard(args, user_id):
    user_id = _uid(user_id)
    viewer, person = _whose(args, user_id)
    person_id = person.id
    project, today = _project_arg(args.get("projectCode")), today_local()

    lists = {k: [] for k in ("overdue", "today", "upcoming", "noDate", "waiting", "completed")}
    since = local_to_utc(today - timedelta(days=DONE_DAYS - 1), time.min)
    rows = _person_rows(_work([person_id], project, since), person_id, viewer, today)
    for d, t, part in rows:
        lists[_bucket(t, part, today)].append(d)
    from app.modules.mis.task.daily import with_completion
    solo = [(d, t) for d, t, part in rows if not part]
    with_completion([d for d, _ in solo], [t for _, t in solo])
    for d, _, part in rows:
        if part:
            d["progress"] = 100 if part.status == "Done" else None

    horizon = (today + timedelta(days=UPCOMING_DAYS)).isoformat()
    lists["upcoming"] += _planned(person_id, project, viewer, today)
    when = lambda r: (r["dueDate"] or r["startDate"] or "9999", r["dueTime"] or "99")          # noqa: E731
    for k in ("overdue", "today", "noDate", "waiting"):
        lists[k].sort(key=when)
    lists["upcoming"].sort(key=lambda r: (r["startDate"] or r["dueDate"], r["startTime"] or "99"))
    later = [r for r in lists["upcoming"] if (r["startDate"] or r["dueDate"]) > horizon]
    lists["upcoming"] = [r for r in lists["upcoming"] if r not in later] + later
    lists["completed"].sort(key=lambda r: r["completedAt"] or "", reverse=True)

    def sees(i, uid):
        return viewer.sees_series(i.series[0]) if i.series else viewer.sees(i.task, uid)
    load = sch.workload([person_id], WEEK, sees)[person_id]
    pending = sum(len(lists[k]) for k in ("overdue", "today", "noDate", "waiting")) + sum(
        1 for r in lists["upcoming"] if not r.get("planned"))
    return res("ok", {
        "person": {"id": person.id, "name": person.username, "empCode": person.emp_code, "isMe": person_id == user_id},
        "today": today.isoformat(), "completedDays": DONE_DAYS,
        "counts": {"today": len(lists["today"]), "overdue": len(lists["overdue"]), "upcoming": len(lists["upcoming"]),
                   "pending": pending, "completed": len(lists["completed"]),
                   "toAccept": sum(1 for d, _, _ in rows if d["acceptStatus"] == "Pending" and d["status"] in OPEN_STATUSES)},
        "lists": lists, "workload": load,
    })


@_wrap
def person_days(args, user_id):
    """One person's tasks of a period, finished ones included: scheduled in it, or given / finished in it."""
    user_id = _uid(user_id)
    lo, hi = svc._date(args.get("from"), "From"), svc._date(args.get("to"), "To")
    if not lo or not hi or hi < lo or (hi - lo).days >= MAX_DAYS:
        raise _Err(f"Choose a period of 1 to {MAX_DAYS} days")
    viewer, person = _whose(args, user_id)
    project, today = _project_arg(args.get("projectCode")), today_local()

    a, b = local_to_utc(lo, time.min), local_to_utc(hi + timedelta(days=1), time.min)
    inside = lambda col: and_(col >= a, col < b)                                               # noqa: E731
    first, last = func.coalesce(MisTask.start_date, MisTask.due_date), func.coalesce(MisTask.due_date, MisTask.start_date)
    dated = and_(first <= hi, last >= lo)
    given = MisTask.id.in_(db.session.query(MisActivity.entity_id).filter(
        MisActivity.entity_type == svc.ENTITY, MisActivity.action == "ASSIGNED", inside(MisActivity.created_at)))
    base = [MisTask.is_deleted.is_(False), MisTask.work_item_type == "Task", MisTask.status != "Cancelled"]
    if project is not False:
        base.append(MisTask.project_id == project.id if project is not None else MisTask.project_id.is_(None))
    opts = (joinedload(MisTask.project), joinedload(MisTask.creator), joinedload(MisTask.assigner))
    work = [(person.id, t, None) for t in MisTask.query.options(*opts).filter(
        *base, MisTask.is_team.is_(False), MisTask.owner_user_id == person.id,
        or_(dated, inside(MisTask.created_at), inside(MisTask.completed_at), given))]
    work += [(person.id, t, m) for m, t in db.session.query(MisTaskMember, MisTask).join(MisTask, MisTask.id == MisTaskMember.task_id)
             .options(*opts).filter(*base, MisTask.is_team.is_(True), MisTaskMember.user_id == person.id,
                                    MisTaskMember.is_removed.is_(False), MisTaskMember.status != "Closed",
                                    or_(dated, inside(MisTask.created_at), inside(MisTaskMember.added_at),
                                        inside(MisTaskMember.completed_at)))]
    rows = [d for d, _, _ in _person_rows(work, person.id, viewer, today)]
    rows += [r for r in _planned(person.id, project, viewer, today, hi) if r["dueDate"] >= lo.isoformat()]
    return res("ok", {"today": today.isoformat(), "from": lo.isoformat(), "to": hi.isoformat(), "rows": rows})


# ─────────────────────────────── my people ─────────────────────────────

def _teams(user_ids):
    """{(user_id, project_id): team name} — the first team of that person in that project."""
    out = {}
    for uid, pid, name in (db.session.query(ProjectUserRole.user_id, ProjectUserRole.project_id, Team.team_type)
                           .join(Team, Team.id == ProjectUserRole.team_id)
                           .filter(ProjectUserRole.user_id.in_(user_ids)).order_by(ProjectUserRole.id.asc())):
        out.setdefault((uid, pid), name)
    return out


def _zero():
    return {"pending": 0, "inProgress": 0, "delayed": 0, "completed": 0, "toAccept": 0}


def _count(c, t, part, today):
    status = part.status if part else t.status
    if status == "Done":
        c["completed"] += 1
        return
    c["pending"] += 1
    c["inProgress"] += status == "In Progress"
    c["delayed"] += t.is_overdue(today)
    c["toAccept"] += t.accept_status == "Pending"


@_wrap
def people_overview(args, user_id):
    """?projectCode= &days=7|30 (completed in the last N days)"""
    user_id = _uid(user_id)
    viewer = _Viewer(user_id)
    people = viewer.people()
    if viewer.scope is not None and not people:
        raise _Err("Nobody is below you in the Organization Structure", 403)
    try:
        days = min(max(int(args.get("days") or 30), 1), 366)
    except ValueError:
        raise _Err("days must be a number")
    project, today = _project_arg(args.get("projectCode")), today_local()
    ids = [u.id for u in people]
    teams = _teams(ids)
    if project:                                             # only people of that project
        inside = {u for (u,) in db.session.query(ProjectUserRole.user_id).filter(ProjectUserRole.project_id == project.id)}
        people = [u for u in people if u.id in inside]
        ids = [u.id for u in people]

    by_person, by_project, by_team = defaultdict(_zero), defaultdict(_zero), defaultdict(_zero)
    project_people, team_people = defaultdict(set), defaultdict(set)
    total = _zero()
    since = local_to_utc(today - timedelta(days=days - 1), time.min)
    for uid, t, part in _work(ids or [-1], project, since):
        if not viewer.sees(t, uid):
            continue
        code = t.project.project_code if t.project else None
        team = (code, teams.get((uid, t.project_id)) or "No team") if t.project_id else (None, "Company tasks")
        for c in (total, by_person[uid], by_project[code], by_team[team]):
            _count(c, t, part, today)
        project_people[code].add(uid)
        team_people[team].add(uid)

    load = sch.workload(ids, WEEK, lambda i, uid: False) if ids else {}
    rows = []
    for u in people:
        week = load.get(u.id) or []
        rows.append({"userId": u.id, "name": u.username, "empCode": u.emp_code, **by_person[u.id],
                     "plannedMinutes": sum(d["minutes"] for d in week), "capacityMinutes": sum(d["capacity"] for d in week),
                     "teams": sorted({name for (uid, pid), name in teams.items()
                                      if uid == u.id and (not project or pid == project.id)})})
    rows.sort(key=lambda r: (-r["delayed"], -r["pending"], (r["name"] or "").lower()))
    return res("ok", {
        "today": today.isoformat(), "days": days, "totals": {**total, "people": len(rows)}, "people": rows,
        "projects": sorted(({"projectCode": k, "people": len(project_people[k]), **c} for k, c in by_project.items()),
                           key=lambda r: (r["projectCode"] is None, r["projectCode"] or "")),
        "teams": sorted(({"projectCode": k[0], "team": k[1], "people": len(team_people[k]), **c} for k, c in by_team.items()),
                        key=lambda r: (r["projectCode"] is None, r["projectCode"] or "", r["team"])),
    })


# ─────────────────────────────── alerts on the screen ──────────────────

@_wrap
def alerts(user_id):
    """Unread task notifications (the web polls this and shows them)."""
    from app.models.communication_models import CommNotification
    user_id = _uid(user_id)
    rows = (CommNotification.query.filter_by(user_id=user_id, is_read=False)
            .filter(CommNotification.notification_type.in_(("mis_task", "mis_calendar"))).order_by(CommNotification.id.desc()).limit(10).all())
    return res("ok", [{"id": n.id, "title": n.title, "body": n.body, "data": n.get_data(),
                       "createdAt": n.created_at.isoformat() if n.created_at else None} for n in rows])


@_wrap
def read_alerts(data, user_id):
    """{ ids: [..] }"""
    from app.models.communication_models import CommNotification
    user_id = _uid(user_id)
    ids = [i for i in data.get("ids") or [] if isinstance(i, int)]
    if ids:
        CommNotification.query.filter(CommNotification.user_id == user_id, CommNotification.id.in_(ids[:100])).update(
            {"is_read": True, "read_at": datetime.utcnow()}, synchronize_session=False)
        db.session.commit()
    return res("ok", [])

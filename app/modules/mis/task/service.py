"""
MIS — Self Task service.

Access rules
  * Own tasks (owner or creator): always allowed, no permission needed.
  * `self_task_all.VIEW` in a project  → see tasks of every member of that
    project, and every task tagged with that project.
  * `self_task_all.EDIT` in a project  → the same, plus edit / assign / delete.
  * `mis_task_dashboard.VIEW/EDIT`     → the Task Dashboard; also sees (not edits) others' tasks
                                         like self_task_all.VIEW. EDIT also sets the working hours.
  * Organization Structure (HRMS, app/modules/hr/org/hierarchy.py) → people BELOW me: view, edit,
    assign, decide reopen (not delete). People ABOVE me: never, even with the permissions above.
  * super_admin → everything, company-wide.
Kinds of task (MisTask.category)
  * solo — my own (may repeat: recurring.py) · team — members with their own parts, side by side or
    one after another (is_sequential) · org — given by a superior: accept / reschedule (schedule.py).
  * Nobody gives a task to someone above them, and the members of a team task in a project are
    people of that project.
The permission is granted by super admin per project (Settings → Role & Designation).
"""
from app.utils.pagination import set_pagination
import logging
from datetime import date, datetime, timedelta
from decimal import Decimal

from flask import g
from sqlalchemy import and_, or_, func

from app.extensions import db
from app.response import res
from app.models.misTask import (
    MisTask, MisActivity, MisTaskReopenRequest, MisTaskMember, TASK_STATUSES, OPEN_STATUSES, TASK_PRIORITIES,
    DEFAULT_PRIORITY, _d,
)
from app.models.user import User
from app.models.project import Project
from app.models.project_role import ProjectUserRole
from app.modules.hr.org.hierarchy import relations
from app.modules.mis.task.scores import task_scores, summary as score_summary
from app.modules.mis.task import workhours as wh

log = logging.getLogger(__name__)

PERM_KEY = "self_task_all"
DASH_KEY = wh.DASH_PERM
ENTITY = "task"
_EDITABLE = ("title", "description", "priority", "startDate", "startTime", "dueDate", "dueTime",
             "estimatedHours", "tags", "handoverUserId", "taskType", "jobQty", "jobUnit")
_SCHEDULE = ("start_date", "start_time", "due_date", "due_time")
LOCKED_MSG = "This task is Done and locked. Raise a reopen request to work on it again."


class _Err(Exception):
    def __init__(self, msg, code=400, data=None):
        super().__init__(msg)
        self.msg, self.code, self.data = msg, code, data


def _wrap(fn):
    """Turn _Err into a JSON response and roll back on anything unexpected."""
    def inner(*a, **kw):
        try:
            return fn(*a, **kw)
        except (_Err, wh.HoursError) as e:
            db.session.rollback()
            return res(e.msg, getattr(e, "data", None) or [], e.code)
    inner.__name__ = fn.__name__
    inner.__doc__ = fn.__doc__
    return inner


# ─────────────────────────────── access ────────────────────────────────

def _uid(user_id):
    try:
        return int(user_id)
    except (TypeError, ValueError):
        raise _Err("Invalid user", 401)


def _is_super(user_id):
    u = User.query.get(user_id)
    return bool(u and u.global_role and u.global_role.name == "super_admin")


def _scope(user_id, action):
    """
    Users and projects whose tasks `user_id` may VIEW/EDIT through the permission.
    Returns None for super admin (= everything), else {"users": set, "projects": set,
    "tree": Relations}. Read it through _covers / scope_filter / scope_people — the tree can
    add people below me and take away people above me.
    Cached on flask.g for the request.
    """
    cache = g.setdefault("_mis_scope", {})
    key = (user_id, action)
    if key in cache:
        return cache[key]

    if _is_super(user_id):
        cache[key] = None
        return None

    from app.modules.setting.permission_service import get_user_permissions

    project_ids = {
        pid for (pid,) in db.session.query(ProjectUserRole.project_id)
        .filter(ProjectUserRole.user_id == user_id, ProjectUserRole.project_id.isnot(None))
        .distinct().all()
    }
    allowed = set()
    for pid in project_ids:
        try:
            perms = get_user_permissions(pid, user_id) or {}
        except Exception:
            db.session.rollback()
            log.warning("permission lookup failed for project %s", pid, exc_info=True)
            continue
        if perms.get(f"{PERM_KEY}.EDIT") or (action == "VIEW" and (
                perms.get(f"{PERM_KEY}.VIEW") or perms.get(f"{DASH_KEY}.VIEW") or perms.get(f"{DASH_KEY}.EDIT"))):
            allowed.add(pid)

    users = set()
    if allowed:
        users = {
            uid for (uid,) in db.session.query(ProjectUserRole.user_id)
            .filter(ProjectUserRole.project_id.in_(allowed), ProjectUserRole.user_id.isnot(None))
            .distinct().all()
        }
    out = {"users": users, "projects": allowed, "tree": relations(user_id)}
    cache[key] = out
    return out


def _covers(scope, task, tree_grants=True):
    """tree_grants=False: being above the owner is not enough (deleting needs the permission)."""
    return covers_person(scope, task.owner_user_id, task.project_id, tree_grants)


def covers_person(scope, person_id, project_id, tree_grants=True):
    """Does the scope open this person's work in that project (None = company level)?"""
    if scope is None:
        return True
    place = scope["tree"].verdict(person_id, project_id)
    if place is False:                                   # the person is above me
        return False
    if place and tree_grants:
        return True
    return person_id in scope["users"] or project_id in scope["projects"]


def scope_filter(scope):
    """SQL twin of _covers, for a scope that is not None (= not super admin)."""
    tree = scope["tree"]
    perms = []
    if scope["users"]:
        perms.append(MisTask.owner_user_id.in_(scope["users"]))
    if scope["projects"]:
        perms.append(MisTask.project_id.in_(scope["projects"]))
    granted = tree.granted_sql(MisTask.owner_user_id, MisTask.project_id)
    if not perms:
        return granted
    not_above = tree.not_above_sql(MisTask.owner_user_id)
    allowed = or_(*perms) if not_above is None else and_(or_(*perms), not_above)
    return or_(granted, allowed)


def scope_people(scope):
    """User ids whose tasks the scope opens (in full or for some project)."""
    return (scope["users"] - scope["tree"].above_any) | scope["tree"].below_any


def hidden_by_tree(task, user_id):
    """The owner is above me in the Organization Structure and I have no part in this task."""
    if user_id in (task.owner_user_id, task.created_by, task.assigned_by) or _is_super(user_id):
        return False
    if relations(user_id).verdict(task.owner_user_id, task.project_id) is not False:
        return False
    return not (task.is_team and _member_row(task, user_id) is not None)


def _can(task, user_id, action):
    if user_id in (task.owner_user_id, task.created_by, task.assigned_by):
        return True
    if action == "VIEW" and task.is_team and _member_row(task, user_id) is not None:
        return True                                  # team members see the whole task + chain
    return _covers(_scope(user_id, action), task)


def _member_row(task, user_id):
    return MisTaskMember.query.filter_by(task_id=task.id, user_id=user_id, is_removed=False).first()


def _member_task_ids(user_id):
    """Sub-query: team tasks where `user_id` is a (not removed) member."""
    return db.session.query(MisTaskMember.task_id).filter(
        MisTaskMember.user_id == user_id, MisTaskMember.is_removed.is_(False))


def _can_assign_to(user_id, target_id, project):
    """May `user_id` give a task to `target_id` (optionally inside `project`)?"""
    if target_id == user_id:
        return True
    scope = _scope(user_id, "EDIT")
    if scope is None:
        return True
    place = scope["tree"].verdict(target_id, project.id if project is not None else None)
    if place is not None:                                # below me in the Organization Structure: yes · above: never
        return place
    if project is not None:
        if project.id not in scope["projects"]:
            return False
        return _is_member(target_id, project.id)
    return target_id in scope["users"]


def _is_member(user_id, project_id):
    return db.session.query(ProjectUserRole.id).filter_by(
        user_id=user_id, project_id=project_id).first() is not None


def _get_task(task_id):
    # Self Task only handles Task-type work items (Epic/Feature/PBI/Bug live on Boards)
    t = MisTask.query.filter_by(id=task_id, is_deleted=False, work_item_type="Task").first()
    if not t:
        raise _Err("Task not found", 404)
    return t


# ─────────────────────────────── parsing ───────────────────────────────

def _date(v, field):
    if v in (None, ""):
        return None
    try:
        return datetime.strptime(str(v)[:10], "%Y-%m-%d").date()
    except ValueError:
        raise _Err(f"{field} must be YYYY-MM-DD")


def _time(v, field):
    """'HH:MM' (24 h) → time; '' / None → None."""
    if v in (None, ""):
        return None
    try:
        return datetime.strptime(str(v)[:5], "%H:%M").time()
    except ValueError:
        raise _Err(f"{field} must be HH:MM (24-hour)")


def _num(v, field):
    if v in (None, ""):
        return None
    try:
        n = float(v)
    except (TypeError, ValueError):
        raise _Err(f"{field} must be a number")
    if n < 0:
        raise _Err(f"{field} cannot be negative")
    return n


def _project(code):
    if not code:
        return None
    p = Project.query.filter_by(project_code=code).first()
    if not p:
        raise _Err("Project not found", 404)
    return p


def _apply_fields(task, data):
    if "title" in data:
        title = (data.get("title") or "").strip()
        if not title:
            raise _Err("Title is required")
        if len(title) > 200:
            raise _Err("Title is too long (max 200)")
        task.title = title
    if "description" in data:
        task.description = data.get("description") or None
    if "priority" in data:
        if data["priority"] not in TASK_PRIORITIES:
            raise _Err(f"priority must be one of {', '.join(TASK_PRIORITIES)}")
        task.priority = data["priority"]
    if "startDate" in data:
        task.start_date = _date(data["startDate"], "startDate")
    if "startTime" in data:
        task.start_time = _time(data["startTime"], "startTime")
    if "dueDate" in data:
        task.due_date = _date(data["dueDate"], "dueDate")
    if "dueTime" in data:
        task.due_time = _time(data["dueTime"], "dueTime")
    if task.start_time and not task.start_date:
        raise _Err("Pick a start date for the start time")
    if task.due_time and not task.due_date:
        raise _Err("Pick a due date for the due time")
    if task.start_date and task.due_date:
        if task.due_date < task.start_date:
            raise _Err("Due date cannot be before start date")
        if (task.due_date == task.start_date and task.start_time and task.due_time
                and task.due_time <= task.start_time):
            raise _Err("Due time must be after start time on the same day")
    if "estimatedHours" in data:
        task.estimated_hours = _num(data["estimatedHours"], "estimatedHours")
    if "taskType" in data:
        code = (data.get("taskType") or "").strip() or None
        if code and code != task.task_type:              # a type removed from the list stays on old tasks
            from app.modules.mis.task.daily import task_types
            if code not in {x["code"] for x in task_types()}:
                raise _Err(f"Unknown task type {code}")
        task.task_type = code
    if "jobQty" in data:
        qty = _num(data["jobQty"], "Job qty")
        qty = round(Decimal(str(qty)), 2) if qty is not None else None
        if task.id and qty and qty != task.job_qty and "doneQty" not in data and not task.is_team:
            from app.modules.mis.task.daily import completed_qty
            done = completed_qty(task)
            if done and qty <= done:
                raise _Err(f"{float(done):g} is already completed, so the job qty must be more than that. "
                           "To finish the task, enter the completed qty in the Daily Task Sheet.")
        task.job_qty = qty
    if "jobUnit" in data:
        task.job_unit = (str(data.get("jobUnit") or "").strip() or None)
        if task.job_unit and len(task.job_unit) > 50:
            raise _Err("Job unit is too long (max 50)")
    if "tags" in data:
        tags = data.get("tags") or []
        if not isinstance(tags, list):
            raise _Err("tags must be a list")
        task.tags = [str(t)[:40] for t in tags][:20]
    if "handoverUserId" in data:
        hid = data.get("handoverUserId")
        if hid in (None, ""):
            task.handover_user_id = None
        else:
            try:
                hid = int(hid)
            except (TypeError, ValueError):
                raise _Err("handoverUserId must be a number")
            hu = User.query.get(hid)
            if not hu or hu.is_active is False:
                raise _Err("Handover user not found or inactive", 404)
            task.handover_user_id = hid


def _log(task_id, user_id, action, old=None, new=None, comment=None):
    db.session.add(MisActivity(entity_type=ENTITY, entity_id=task_id, user_id=user_id,
                               action=action, old_value=old, new_value=new, comment=comment))


# Allowed moves. The work clock runs only while In Progress.
#   To Do → In Progress (= Start: clock on) · To Do → Cancelled
#   In Progress ↔ On Hold (pause / resume) · In Progress / On Hold → Done (clock stops, task LOCKS) or Cancelled
#   Done → nothing (only a higher level reopens it, see reopen requests) · Cancelled → To Do (restore)
_MOVES = {
    "To Do": {"In Progress", "Cancelled"},
    "In Progress": {"On Hold", "Done", "Cancelled"},
    "On Hold": {"In Progress", "Done", "Cancelled"},
    "Done": set(),
    "Cancelled": {"To Do"},
}


def _stop_clock(task, now):
    """Close the running session: working-hours time → worked, after-hours time → overtime
    (only when this run was continued as overtime; otherwise it is not counted)."""
    if task.run_started_at:
        office, after = wh.split_seconds(task.run_started_at, now)
        task.worked_seconds = (task.worked_seconds or 0) + office
        if task.run_overtime:
            task.overtime_seconds = (task.overtime_seconds or 0) + after
        task.run_started_at = None
    task.run_overtime = False


OVERTIME_ASK = "Start this as overtime? Outside office hours, time is counted only as overtime."


def _set_status(task, new_status, overtime=None):
    """overtime: None = no working-hours check (Boards drag; the clock just does not count after
    hours and auto_tick pauses it) · False = refuse to start after hours (asks for overtime) ·
    True = start / resume as overtime."""
    if new_status not in TASK_STATUSES:
        raise _Err(f"status must be one of {', '.join(TASK_STATUSES)}")
    old = task.status
    if old == new_status:
        return None
    if old == "Done":
        raise _Err(LOCKED_MSG, 409)
    if new_status not in _MOVES.get(old, set()):
        if new_status in ("Done", "On Hold") and old == "To Do":
            raise _Err("Press Start first — the work time is measured from Start to Done")
        raise _Err(f"Cannot move from {old} to {new_status}")
    now = datetime.utcnow()
    if new_status in ("Done", "Cancelled"):
        _close_reschedules(task, task.owner_user_id, f"The task is {new_status}")
    if new_status == "In Progress":                      # start or resume → clock on
        if overtime is False and wh.calendar().state(now) == "after":
            raise _Err(f"{wh.calendar().closed_reason(now)} {OVERTIME_ASK}", 409, {"needsOvertime": True})
        _accept(task, task.owner_user_id, "Work started")
        task.started_at = task.started_at or now
        task.run_started_at = now
        task.run_overtime = bool(overtime)
    elif new_status in ("On Hold", "Done", "Cancelled"):
        _stop_clock(task, now)
    if new_status == "Done":
        task.completed_at = now
        task.actual_hours = round((task.worked_seconds or 0) / 3600, 2)
    task.status = new_status
    return old


# ── organisation tasks: given by a superior ──

def _give(task, giver_id):
    """The task was just handed to its owner by `giver_id` (themself = a solo task again)."""
    own = task.owner_user_id == giver_id
    task.assigned_by = giver_id
    task.accept_status, task.accepted_at = None if own else "Pending", None


def _accept(task, user_id, comment=None):
    if task.accept_status == "Pending":
        task.accept_status, task.accepted_at = "Accepted", datetime.utcnow()
        _log(task.id, user_id, "ACCEPTED", comment=comment)


def _close_reschedules(task, user_id, note):
    if task.id and task.accept_status:
        from app.modules.mis.task.schedule import close_requests
        close_requests(task, user_id, note)


def _keep_schedule(task, user_id, before):
    """The person who received an Organisation Task does not move its time by hand: they accept, ask
    for another time or use automatic rescheduling. before = tuple of the old times."""
    if (task.accept_status and task.category == "org" and user_id == task.owner_user_id
            and before != tuple(getattr(task, k) for k in _SCHEDULE)):
        raise _Err("Your superior set the time of this task. Use Request rescheduling to change it", 403)


def _require_unlocked(task):
    if task.is_locked:
        raise _Err(LOCKED_MSG, 409)


# ─────────────────────────────── WhatsApp ──────────────────────────────

def _notify_assigned(task, assigner_id):
    """Tell the new owner at once: screen / phone notification + WhatsApp. Never raises."""
    due = f"Due {task.due_date.strftime('%d-%m-%Y')}{task.due_time.strftime(' %H:%M') if task.due_time else ''}" if task.due_date else None
    _alert(task.owner_user_id, task, "New task", assigner_id, "ASSIGNED", due)
    try:
        import os
        from app.modules.communication.whatsapp_service import send_template
        owner = User.query.get(task.owner_user_id)
        phone = owner and (owner.wp_mobile or owner.mobile)
        if not phone:
            return
        assigner = User.query.get(assigner_id)
        base = (os.getenv("FRONTEND_BASE_URL") or "").rstrip("/")
        link = f"{base}/task-management/todo?task={task.task_uuid}"
        due = task.due_date.strftime("%d-%m-%Y") if task.due_date else "No due date"
        send_template(
            phone=phone,
            template_name=os.getenv("WA_TEMPLATE_TASK_ASSIGNED", "erp_action_required"),
            body_params={
                "module_name": f"Task ({task.priority}) – {task.title[:60]}",
                "doc_no": f"{task.task_code} · Due {due}",
                "project_code": task.project.project_code if task.project else "Company",
                "actor_name": assigner.username if assigner else "ERP",
                "current_level": task.status,
                "pdf_url": link,
                "action_url": link,
            },
            doc_no=task.task_code,
            module_code="mis_task",
            record_id=task.id,
            project_code=task.project.project_code if task.project else None,
            event="ASSIGNED",
        )
    except Exception:
        log.warning("Task WhatsApp notify failed for %s", getattr(task, "id", None), exc_info=True)


# ─────────────────────────────── queries ───────────────────────────────

_GIVER = func.coalesce(MisTask.assigned_by, MisTask.created_by)      # SQL twin of MisTask.giver_id


def _scoped_query(user_id, scope_name, project_code=None):
    q = MisTask.query.filter(MisTask.is_deleted.is_(False), MisTask.work_item_type == "Task")
    if scope_name == "mine":                             # my own (non-team) tasks — mobile + My Profile
        q = q.filter(MisTask.owner_user_id == user_id, MisTask.is_team.is_(False))
    elif scope_name == "my_all":                         # everything I am in: mine, given by me, my teams
        q = q.filter(or_(MisTask.owner_user_id == user_id, MisTask.created_by == user_id,
                         MisTask.assigned_by == user_id, MisTask.id.in_(_member_task_ids(user_id))))
    elif scope_name == "solo":                           # my own tasks for myself
        q = q.filter(MisTask.owner_user_id == user_id, MisTask.is_team.is_(False), _GIVER == user_id)
    elif scope_name in ("org", "org_to_me", "org_by_me"):  # given to me by a superior / by me to my people
        to_me = and_(MisTask.owner_user_id == user_id, _GIVER != user_id)
        by_me = and_(MisTask.owner_user_id != user_id, or_(MisTask.created_by == user_id, MisTask.assigned_by == user_id))
        q = q.filter(MisTask.is_team.is_(False),
                     {"org": or_(to_me, by_me), "org_to_me": to_me, "org_by_me": by_me}[scope_name])
    elif scope_name == "self":                           # only tasks I created (not team tasks)
        q = q.filter(MisTask.created_by == user_id, MisTask.is_team.is_(False))
    elif scope_name == "team_task":                      # team tasks I created or am a member of
        q = q.filter(MisTask.is_team.is_(True), or_(MisTask.created_by == user_id,
                                                     MisTask.id.in_(_member_task_ids(user_id))))
    elif scope_name == "assigned_by_me":
        q = q.filter(MisTask.created_by == user_id, MisTask.owner_user_id != user_id)
    elif scope_name in ("team", "all"):
        scope = _scope(user_id, "VIEW")
        if scope is not None:
            if not scope["projects"] and not scope_people(scope):
                raise _Err("You do not have permission to view other users' tasks", 403)
            conds = [MisTask.owner_user_id == user_id, MisTask.created_by == user_id,
                     MisTask.id.in_(_member_task_ids(user_id)), scope_filter(scope)]
            q = q.filter(or_(*conds))
    else:
        raise _Err("scope must be mine, my_all, solo, org, org_to_me, org_by_me, self, team_task, assigned_by_me, team or all")

    if project_code:
        if project_code.lower() == "company":
            q = q.filter(MisTask.project_id.is_(None))
        else:
            q = q.filter(MisTask.project_id == _project(project_code).id)
    return q


@_wrap
def list_tasks(args, user_id):
    user_id = _uid(user_id)
    q = _scoped_query(user_id, (args.get("scope") or "mine").strip(), args.get("projectCode"))
    today = date.today()

    status = args.get("status")
    if status:
        statuses = [s for s in status.split(",") if s]
        q = q.filter(MisTask.status.in_(statuses))
    if args.get("priority"):
        q = q.filter(MisTask.priority.in_([p for p in args["priority"].split(",") if p]))
    if args.get("ownerUserId"):
        try:
            q = q.filter(MisTask.owner_user_id == int(args["ownerUserId"]))
        except ValueError:
            raise _Err("ownerUserId must be a number")
    if args.get("fromDate"):
        q = q.filter(MisTask.due_date >= _date(args["fromDate"], "fromDate"))
    if args.get("toDate"):
        q = q.filter(MisTask.due_date <= _date(args["toDate"], "toDate"))
    if str(args.get("overdue", "")).lower() in ("1", "true"):
        q = q.filter(MisTask.status.in_(OPEN_STATUSES), MisTask.due_date < today)
    search = (args.get("search") or "").strip()
    if search:
        like = f"%{search}%"
        q = q.filter(or_(MisTask.title.ilike(like), MisTask.task_code.ilike(like),
                         MisTask.description.ilike(like)))

    try:
        page = max(int(args.get("page") or 1), 1)
        per_page = min(max(int(args.get("limit") or args.get("perPage") or 50), 1), 200)
    except ValueError:
        raise _Err("page/perPage must be numbers")

    total = q.count()
    rows = (q.order_by(
                # open first, then by due date (no due date last), newest first
                db.case((MisTask.status.in_(OPEN_STATUSES), 0), else_=1),
                MisTask.due_date.is_(None), MisTask.due_date.asc(), MisTask.id.desc())
            .offset((page - 1) * per_page).limit(per_page).all())
    set_pagination(total, page, per_page)  # standard top-level "pagination"
    cal = wh.calendar()
    from app.modules.mis.task.daily import with_completion
    items = _with_team_summary(_with_reopen_flags([{**t.to_dict(today), **task_scores(t, cal=cal)} for t in rows]), user_id)
    return res("ok", {
        "items": with_completion(items, rows),
        "total": total, "page": page, "perPage": per_page,
    })


@_wrap
def get_task(task_id, user_id):
    user_id = _uid(user_id)
    t = _get_task(task_id)
    if not _can(t, user_id, "VIEW"):
        raise _Err("You do not have access to this task", 403)
    acts = (MisActivity.query.filter_by(entity_type=ENTITY, entity_id=t.id)
            .order_by(MisActivity.created_at.desc(), MisActivity.id.desc()).all())
    from app.modules.mis.task.daily import with_completion
    out = with_completion([{**t.to_dict(), **task_scores(t)}], [t])[0]
    out["activity"] = [a.to_dict() for a in acts]
    out["canEdit"] = _can(t, user_id, "EDIT") and not t.is_locked
    out["canStart"] = _can(t, user_id, "EDIT") and t.status == "To Do" and not t.is_team
    if t.is_team:
        members = _parts(t)
        turn = _current_part(t, members)
        out["members"] = [{**m.to_dict(), "isCurrent": turn is not None and m.id == turn.id,
                           "isWaiting": not _turn_ok(t, m, turn)} for m in members]
        out["myPartId"] = next((m.id for m in members if m.user_id == user_id), None)
        out["canManageTeam"] = out["canEdit"] and t.status != "Cancelled"
    if t.category == "org":
        from app.models.misTask import MisTaskReschedule
        from app.modules.mis.task.schedule import can_decide
        moves = MisTaskReschedule.query.filter_by(task_id=t.id).order_by(MisTaskReschedule.id.desc()).all()
        waiting = next((m for m in moves if m.status == "Pending"), None)
        out["reschedules"] = [m.to_dict() for m in moves]
        out["pendingReschedule"] = waiting.to_dict() if waiting else None
        out["canDecideReschedule"] = bool(waiting) and can_decide(t, user_id, waiting.requested_by)
        out["canReschedule"] = t.owner_user_id == user_id and t.status in OPEN_STATUSES and waiting is None
    reqs = (MisTaskReopenRequest.query.filter_by(task_id=t.id)
            .order_by(MisTaskReopenRequest.created_at.desc(), MisTaskReopenRequest.id.desc()).all())
    pending = next((r for r in reqs if r.status == "Pending"), None)
    out["reopenRequests"] = [r.to_dict() for r in reqs]
    out["pendingReopen"] = pending.to_dict() if pending else None
    out["canRequestReopen"] = t.is_locked and pending is None and user_id in (t.owner_user_id, t.created_by)
    out["canReopen"] = t.is_locked and _is_higher_level(t, user_id)
    out["canDecideReopen"] = bool(pending) and _can_decide(t, user_id, pending.requested_by)
    return res("ok", out)


@_wrap
def get_task_by_uuid(task_uuid, user_id):
    t = MisTask.query.filter_by(task_uuid=task_uuid, is_deleted=False, work_item_type="Task").first()
    if not t:
        return res("Task not found", [], 404)
    return get_task(t.id, user_id)


def _insert(t, user_id):
    """Save a new task: number, default type, timeline."""
    if not t.task_type:
        from app.modules.mis.task.daily import task_types
        t.task_type = task_types()[0]["code"]
    db.session.add(t)
    db.session.flush()
    t.task_code = f"TSK-{date.today().year}-{t.id:05d}"
    _log(t.id, user_id, "CREATED", new=t.title)


@_wrap
def create_task(data, user_id):
    user_id = _uid(user_id)
    project = _project(data.get("projectCode"))
    is_team = bool(data.get("isTeam"))
    team = _parse_members(data.get("members"), user_id, project) if is_team else []
    owner_id = user_id if is_team else (data.get("ownerUserId") or user_id)
    try:
        owner_id = int(owner_id)
    except (TypeError, ValueError):
        raise _Err("ownerUserId must be a number")
    owner = User.query.get(owner_id)
    if not owner or owner.is_active is False:
        raise _Err("Assignee not found or inactive", 404)
    if not _can_assign_to(user_id, owner_id, project):
        raise _Err("You can only assign tasks to users you manage in this project", 403)

    t = MisTask(owner_user_id=owner_id, created_by=user_id, is_team=is_team,
                is_sequential=is_team and bool(data.get("isSequential")),
                project_id=project.id if project else None,
                priority=data.get("priority") or DEFAULT_PRIORITY, status="To Do")
    if "title" not in data:
        raise _Err("Title is required")
    _apply_fields(t, {k: data[k] for k in _EDITABLE if k in data})
    if data.get("status") and data["status"] != "To Do":
        raise _Err("A new task starts as To Do — press Start when work begins")

    _insert(t, user_id)
    if owner_id != user_id:
        _give(t, user_id)
        _log(t.id, user_id, "ASSIGNED", new=owner.username)
    added = _add_members(t, team, user_id)
    db.session.commit()

    if owner_id != user_id:
        _notify_assigned(t, user_id)
    _tell_members(t, added, user_id)
    return res("Team task created" if is_team else "Task created", t.to_dict(), 201)


@_wrap
def update_task(task_id, data, user_id):
    user_id = _uid(user_id)
    t = _get_task(task_id)
    if not _can(t, user_id, "EDIT"):
        raise _Err("You do not have permission to edit this task", 403)
    _require_unlocked(t)

    if t.is_team and data.get("status"):
        raise _Err("A team task follows its members' parts — use Close to finish it early")
    if t.is_team:
        data = {k: v for k, v in data.items() if k != "ownerUserId"}

    changes = []
    before = {k: getattr(t, k) for k in ("title", "priority", "due_date")}
    times = tuple(getattr(t, k) for k in _SCHEDULE)
    old_handover = t.handover_user_id
    _apply_fields(t, {k: data[k] for k in _EDITABLE if k in data})
    _keep_schedule(t, user_id, times)
    if times != tuple(getattr(t, k) for k in _SCHEDULE):
        _close_reschedules(t, user_id, "The time was changed by hand")
    if t.is_team and "isSequential" in data and bool(data["isSequential"]) != t.is_sequential:
        if any(m.status != "Pending" for m in _parts(t)):
            raise _Err("The way of working can be changed only before anyone starts")
        t.is_sequential = bool(data["isSequential"])
        changes.append(("UPDATED", "way of working", "One after another" if t.is_sequential else "All together"))

    if "projectCode" in data:
        project = _project(data.get("projectCode"))
        new_pid = project.id if project else None
        if new_pid != t.project_id:
            if project and not _can_assign_to(user_id, t.owner_user_id, project):
                raise _Err("Owner is not a member of that project, or you cannot manage it", 403)
            if project and t.is_team:
                _check_team([m.user for m in _parts(t)], project)
            t.project_id = new_pid
            changes.append(("UPDATED", "project", project.project_code if project else "Company"))

    reassigned = False
    new_owner_id = None
    if data.get("ownerUserId") not in (None, ""):
        try:
            new_owner_id = int(data["ownerUserId"])
        except (TypeError, ValueError):
            raise _Err("ownerUserId must be a number")
    if new_owner_id is not None and new_owner_id != t.owner_user_id:
        new_owner = User.query.get(new_owner_id)
        if not new_owner or new_owner.is_active is False:
            raise _Err("Assignee not found or inactive", 404)
        if not _can_assign_to(user_id, new_owner.id, t.project):
            raise _Err("You can only assign tasks to users you manage in this project", 403)
        old_name = t.owner.username if t.owner else None
        _close_reschedules(t, user_id, "The task was given to someone else")
        t.owner_user_id = new_owner.id
        _give(t, user_id)
        _log(t.id, user_id, "ASSIGNED", old=old_name, new=new_owner.username)
        reassigned = new_owner.id != user_id

    if data.get("status"):
        old = _set_status(t, data["status"])
        if old:
            _log(t.id, user_id, "STATUS", old=old, new=t.status)

    for k, v in before.items():
        if getattr(t, k) != v:
            changes.append(("UPDATED", k, getattr(t, k)))
    if t.handover_user_id != old_handover:
        hu = User.query.get(t.handover_user_id) if t.handover_user_id else None
        changes.append(("UPDATED", "handover", hu.username if hu else None))
    for action, field, val in changes:
        _log(t.id, user_id, action, old=field, new=str(val) if val is not None else None)

    db.session.commit()
    if reassigned:
        _notify_assigned(t, user_id)
    return res("Task updated", t.to_dict())


@_wrap
def change_status(task_id, data, user_id):
    user_id = _uid(user_id)
    t = _get_task(task_id)
    if not _can(t, user_id, "EDIT"):
        raise _Err("You do not have permission to change this task", 403)
    if not data.get("status"):
        raise _Err("status is required")
    if t.is_team:
        return _team_set_status(t, user_id, data["status"], (data.get("comment") or "").strip() or None)
    old = _set_status(t, data["status"], overtime=bool(data.get("overtime")))
    if old:
        _log(t.id, user_id, "STATUS", old=old, new=t.status, comment=data.get("comment") or None)
        db.session.commit()
    return res("Status updated", t.to_dict())


@_wrap
def add_comment(task_id, data, user_id):
    user_id = _uid(user_id)
    t = _get_task(task_id)
    if not _can(t, user_id, "VIEW"):
        raise _Err("You do not have access to this task", 403)
    _require_unlocked(t)
    text = (data.get("comment") or "").strip()
    if not text:
        raise _Err("comment is required")
    _log(t.id, user_id, "COMMENT", comment=text[:2000])
    db.session.commit()
    return res("Comment added", [], 201)


@_wrap
def delete_task(task_id, user_id):
    user_id = _uid(user_id)
    t = _get_task(task_id)
    own = t.created_by == user_id
    if not own and not _covers(_scope(user_id, "EDIT"), t, tree_grants=False):
        raise _Err("Only the creator or a permitted manager can delete this task", 403)
    _require_unlocked(t)
    t.is_deleted = True
    _log(t.id, user_id, "DELETED")
    db.session.commit()
    return res("Task deleted", [])


@_wrap
def task_stats(args, user_id):
    user_id = _uid(user_id)
    q = _scoped_query(user_id, (args.get("scope") or "mine").strip(), args.get("projectCode"))
    today = date.today()
    sub = q.with_entities(MisTask.id, MisTask.status, MisTask.due_date, MisTask.completed_at).subquery()

    by_status = dict(db.session.query(sub.c.status, func.count()).group_by(sub.c.status).all())
    # overdue to the minute when a due time is set (same rule as each task's isOverdue)
    overdue = sum(1 for t in q.filter(MisTask.status.in_(OPEN_STATUSES), MisTask.due_date <= today).all()
                  if t.is_overdue(today))
    due_today = db.session.query(func.count()).select_from(sub).filter(
        sub.c.status.in_(OPEN_STATUSES), sub.c.due_date == today).scalar() or 0
    week_start = today.toordinal() - today.weekday()
    done_week = db.session.query(func.count()).select_from(sub).filter(
        sub.c.status == "Done",
        sub.c.completed_at >= datetime.fromordinal(week_start)).scalar() or 0

    return res("ok", {
        "byStatus": {s: by_status.get(s, 0) for s in TASK_STATUSES},
        "open": sum(by_status.get(s, 0) for s in OPEN_STATUSES),
        "overdue": overdue,
        "dueToday": due_today,
        "doneThisWeek": done_week,
        "running": q.filter(MisTask.run_started_at.isnot(None)).count(),
        "reopenToDecide": len(_decidable_requests(user_id)),
        "rescheduleToDecide": len(_reschedules_to_decide(user_id)),
        # Effort / Result / Productive Hour Ratio over tasks done this month
        "scores": score_summary(q.filter(
            MisTask.status == "Done",
            MisTask.completed_at >= datetime(today.year, today.month, 1)).all()),
    })


def _reschedules_to_decide(user_id):
    from app.modules.mis.task.schedule import decidable
    return decidable(user_id)


@_wrap
def my_access(user_id):
    """What the frontend needs to decide which tabs/filters to show."""
    user_id = _uid(user_id)
    view = _scope(user_id, "VIEW")
    edit = _scope(user_id, "EDIT")
    return res("ok", {
        "isSuperAdmin": view is None,
        "canViewOthers": view is None or bool(view["projects"] or scope_people(view)),
        "canEditOthers": edit is None or bool(edit["projects"] or scope_people(edit)),
        "canDashboard": wh.can_view_dashboard(user_id),
        "canSetHours": wh.can_manage(user_id),
        "workHours": wh.get_settings(),
    })


@_wrap
def assignable_users(args, user_id):
    """Users the caller may assign a task to (optionally within a project)."""
    user_id = _uid(user_id)
    project = _project(args.get("projectCode"))
    if args.get("purpose") == "team":
        # team members: people of the project (anyone active for a company task)
        q = User.query.filter(or_(User.is_active.is_(True), User.is_active.is_(None)))
        if project is not None:
            q = q.filter(User.id.in_(db.session.query(ProjectUserRole.user_id).filter(
                ProjectUserRole.project_id == project.id)))
        users = q.order_by(User.username.asc()).all()
        return res("ok", [{"id": u.id, "name": u.username, "empCode": u.emp_code} for u in users])
    if args.get("purpose") == "handover":
        # handover is informational: anyone active in the project (or anyone, for company tasks)
        q = User.query.filter(or_(User.is_active.is_(True), User.is_active.is_(None)))
        if project is not None:
            members = db.session.query(ProjectUserRole.user_id).filter(ProjectUserRole.project_id == project.id)
            q = q.filter(or_(User.id.in_(members), User.id == user_id))
        users = q.order_by(User.username.asc()).all()
        return res("ok", [{"id": u.id, "name": u.username, "empCode": u.emp_code} for u in users])
    scope = _scope(user_id, "EDIT")

    q = User.query.filter(or_(User.is_active.is_(True), User.is_active.is_(None)))
    if project is not None:
        if scope is not None and project.id not in scope["projects"]:
            q = q.filter(User.id.in_({user_id} | scope["tree"].below.get(project.id, set())))
        else:
            members = db.session.query(ProjectUserRole.user_id).filter(
                ProjectUserRole.project_id == project.id)
            q = q.filter(or_(User.id.in_(members), User.id == user_id))
            if scope is not None and scope["tree"].above_any:
                q = q.filter(User.id.notin_(scope["tree"].above_any))
    elif scope is not None:
        q = q.filter(User.id.in_({user_id} | (scope["users"] - scope["tree"].above_any) | scope["tree"].below_company))

    users = q.order_by(User.username.asc()).all()
    return res("ok", [{"id": u.id, "name": u.username, "empCode": u.emp_code} for u in users])


@_wrap
def viewable_owners(args, user_id):
    """Users whose tasks the caller can see — for the Employee filter."""
    user_id = _uid(user_id)
    scope = _scope(user_id, "VIEW")
    q = User.query
    if scope is not None:
        q = q.filter(User.id.in_({user_id} | scope_people(scope)))
    users = q.order_by(User.username.asc()).all()
    return res("ok", [{"id": u.id, "name": u.username, "empCode": u.emp_code} for u in users])


# ─────────────────────────────── start / reopen ────────────────────────

@_wrap
def start_task(task_id, user_id, data=None):
    """Start button: To Do → In Progress (clock on). Also resumes an On Hold task.
    After working hours it asks first (409 needsOvertime) unless data.overtime is true."""
    user_id = _uid(user_id)
    t = _get_task(task_id)
    if not _can(t, user_id, "EDIT"):
        raise _Err("You do not have permission to start this task", 403)
    if t.is_team:
        raise _Err("In a team task each member starts their own part")
    if t.status == "In Progress":
        return res("Already running", t.to_dict())
    ot = bool((data or {}).get("overtime"))
    old = _set_status(t, "In Progress", overtime=ot)
    _log(t.id, user_id, "STARTED" if old == "To Do" else "STATUS", old=old, new="In Progress",
         comment="Overtime" if ot else None)
    db.session.commit()
    return res("Started — the work time is being measured", t.to_dict())


def _is_higher_level(task, user_id):
    """Someone above the owner: super admin, above them in the Organization Structure, a manager with
    self_task_all.EDIT over the task (and not below the owner),
    or the person who gave the task to someone else."""
    if _is_super(user_id):
        return True
    if user_id == task.owner_user_id:
        return False
    if task.created_by == user_id:
        return True
    return _covers(_scope(user_id, "EDIT"), task)


def _can_decide(task, user_id, requester_id):
    return user_id != requester_id and _is_higher_level(task, user_id)


def _decidable_requests(user_id):
    pend = (MisTaskReopenRequest.query.join(MisTask, MisTask.id == MisTaskReopenRequest.task_id)
            .filter(MisTaskReopenRequest.status == "Pending", MisTask.is_deleted.is_(False)).all())
    return [r for r in pend if _can_decide(r.task, user_id, r.requested_by)]


def _with_reopen_flags(rows):
    ids = [r["id"] for r in rows if r.get("isLocked")]
    if not ids:
        return rows
    pending = {tid for (tid,) in db.session.query(MisTaskReopenRequest.task_id).filter(
        MisTaskReopenRequest.task_id.in_(ids), MisTaskReopenRequest.status == "Pending")}
    for r in rows:
        r["reopenPending"] = r["id"] in pending
    return rows


def _reopen(task, user_id):
    """Unlock a Done task: back to In Progress, clock resumes, counted as rework (quality)."""
    task.status = "In Progress"
    task.completed_at = None
    task.run_started_at = None if task.is_team else datetime.utcnow()   # team: no task clock
    task.run_overtime = False
    task.reopen_count = (task.reopen_count or 0) + 1


def _tell(user_id, task, state, actor_id, event, body=None):
    """Screen / phone notification and WhatsApp to one person. Call after the commit. Never raises."""
    if user_id == actor_id:
        return
    _alert(user_id, task, state, actor_id, event, body)
    _notify_user(user_id, task, state, actor_id, event, label="Task")


def _alert(user_id, task, state, actor_id, event, body=None):
    """In-app notification; TaskAlerts on the web shows it within half a minute, phones get a push."""
    try:
        from app.modules.communication.chatting.notification_service import push_notification
        actor = User.query.get(actor_id)
        text = f"{task.task_code} · {task.title[:80]}" + (f"\n{str(body)[:300]}" if body else "")
        push_notification(user_id, "mis_task", f"{state} · {actor.username if actor else 'ERP'}", text,
                          {"taskId": task.id, "uuid": task.task_uuid, "event": event,
                           "link": f"/task-management/todo?task={task.task_uuid}"})
    except Exception:
        db.session.rollback()
        log.warning("Task notification failed for %s", getattr(task, "id", None), exc_info=True)


def _notify_user(user_id, task, state, actor_id, event, label="Task reopen"):
    """WhatsApp to one person about a task. Never raises."""
    try:
        import os
        from app.modules.communication.whatsapp_service import send_template
        u = User.query.get(user_id)
        phone = u and (u.wp_mobile or u.mobile)
        if not phone:
            return
        actor = User.query.get(actor_id)
        link = f"{(os.getenv('FRONTEND_BASE_URL') or '').rstrip('/')}/task-management/todo?task={task.task_uuid}"
        send_template(
            phone=phone,
            template_name=os.getenv("WA_TEMPLATE_TASK_ASSIGNED", "erp_action_required"),
            body_params={
                "module_name": f"{label} – {task.title[:60]}",
                "doc_no": task.task_code,
                "project_code": task.project.project_code if task.project else "Company",
                "actor_name": actor.username if actor else "ERP",
                "current_level": state,
                "pdf_url": link,
                "action_url": link,
            },
            doc_no=task.task_code, module_code="mis_task", record_id=task.id,
            project_code=task.project.project_code if task.project else None, event=event,
        )
    except Exception:
        log.warning("Task reopen WhatsApp failed for %s", getattr(task, "id", None), exc_info=True)


@_wrap
def request_reopen(task_id, data, user_id):
    user_id = _uid(user_id)
    t = _get_task(task_id)
    if not t.is_locked:
        raise _Err("Only a Done task needs a reopen request")
    if user_id not in (t.owner_user_id, t.created_by):
        raise _Err("Only the task owner can ask to reopen it", 403)
    reason = (data.get("reason") or "").strip()
    if not reason:
        raise _Err("Say why the task must be reopened")
    if MisTaskReopenRequest.query.filter_by(task_id=t.id, status="Pending").first():
        raise _Err("A reopen request is already waiting for a decision", 409)
    r = MisTaskReopenRequest(task_id=t.id, requested_by=user_id, reason=reason[:2000])
    db.session.add(r)
    _log(t.id, user_id, "REOPEN_REQUESTED", comment=reason[:2000])
    db.session.commit()
    if t.created_by != user_id:                         # the person who gave the task hears about it
        _notify_user(t.created_by, t, "Reopen requested", user_id, "REOPEN_REQUESTED")
    return res("Reopen request sent", r.to_dict(), 201)


@_wrap
def list_reopen_requests(args, user_id):
    """scope=decide (waiting for me) | mine (I asked)."""
    user_id = _uid(user_id)
    scope = (args.get("scope") or "decide").strip()
    if scope == "decide":
        rows = _decidable_requests(user_id)
    elif scope == "mine":
        rows = (MisTaskReopenRequest.query.filter_by(requested_by=user_id)
                .order_by(MisTaskReopenRequest.created_at.desc()).all())
    else:
        raise _Err("scope must be decide or mine")
    return res("ok", [r.to_dict() for r in rows])


@_wrap
def decide_reopen(request_id, data, user_id):
    user_id = _uid(user_id)
    r = MisTaskReopenRequest.query.get(request_id)
    if not r or not r.task or r.task.is_deleted:
        raise _Err("Request not found", 404)
    if r.status != "Pending":
        raise _Err(f"Already {r.status.lower()}", 409)
    t = r.task
    if not _can_decide(t, user_id, r.requested_by):
        raise _Err("Only a higher level (not the requester) can decide this", 403)
    approve = data.get("approve")
    if not isinstance(approve, bool):
        raise _Err("approve must be true or false")
    note = (data.get("note") or "").strip() or None
    if not approve and not note:
        raise _Err("Give a reason for rejecting")
    r.status = "Approved" if approve else "Rejected"
    r.decided_by, r.decided_at, r.decision_note = user_id, datetime.utcnow(), note
    if approve:
        _reopen(t, user_id)
        _log(t.id, user_id, "REOPENED", old="Done", new="In Progress", comment=note)
    else:
        _log(t.id, user_id, "REOPEN_REJECTED", comment=note)
    db.session.commit()
    _notify_user(r.requested_by, t, "Reopen approved" if approve else "Reopen rejected", user_id,
                 "REOPEN_APPROVED" if approve else "REOPEN_REJECTED")
    return res("Task reopened" if approve else "Request rejected", r.to_dict())


@_wrap
def reopen_direct(task_id, data, user_id):
    """A higher level reopens a Done task themself (no request needed)."""
    user_id = _uid(user_id)
    t = _get_task(task_id)
    if not t.is_locked:
        raise _Err("Task is not locked")
    if not _is_higher_level(t, user_id):
        raise _Err("Only a higher level can reopen a Done task — raise a request instead", 403)
    note = (data.get("note") or "").strip() or None
    for r in MisTaskReopenRequest.query.filter_by(task_id=t.id, status="Pending").all():
        r.status, r.decided_by, r.decided_at, r.decision_note = "Approved", user_id, datetime.utcnow(), note
    _reopen(t, user_id)
    _log(t.id, user_id, "REOPENED", old="Done", new="In Progress", comment=note)
    db.session.commit()
    if t.owner_user_id != user_id:
        _notify_user(t.owner_user_id, t, "Reopened", user_id, "REOPENED")
    return res("Task reopened", t.to_dict())


# ─────────────────────────────── team tasks ────────────────────────────
# A Team Task belongs to its creator (owner = creator). Members (people of the project; anyone for a
# company task) each have their own part: Pending → In Progress → Done (with a note). The task's status follows:
# no part started → To Do · some started → In Progress · every part Done → Done (locked).
# The creator (or a manager with EDIT) adds / removes members, sends a Done part back,
# or closes the task early (open parts → Closed). Every step lands in mis_activity — the chain.
# is_sequential: the parts are done one after another in the order of seq. Finishing a part hands the
# work over to the next member, who is told; nobody can start before their turn.

def _parts(t):
    return t.members.filter_by(is_removed=False).order_by(MisTaskMember.seq.asc(), MisTaskMember.id.asc()).all()


def _current_part(t, parts=None):
    """Handover chain: the part the work is with now. None when finished or when all work together."""
    if not t.is_sequential:
        return None
    return next((m for m in (_parts(t) if parts is None else parts) if m.status in ("Pending", "In Progress")), None)


def _turn_ok(t, m, current=None):
    """May this member work on their part now?"""
    if not t.is_sequential or m.status != "Pending":
        return True
    current = current or _current_part(t)
    return current is None or current.id == m.id


def _tell_members(t, added, actor_id):
    """New members hear about their part; in a handover chain only the one whose turn it is must act."""
    current = _current_part(t)
    for m in added:
        if m.user_id != actor_id:
            waits = current is not None and current.id != m.id
            _tell(m.user_id, t, "Team task – wait for your turn" if waits else "Team task – your part", actor_id,
                  "TEAM_MEMBER_ADDED", body=m.part)


def _hand_over(t, from_name, actor_id, note=None):
    """The next member's turn has come. Logs it and returns the member to tell (after the commit)."""
    nxt = _current_part(t)
    if nxt is None or nxt.status != "Pending":
        return None
    _log(t.id, actor_id, "HANDED_OVER", old=from_name, new=nxt.user.username if nxt.user else None, comment=note)
    return nxt


def _check_team(users, project):
    if project is None:
        return
    ids = {u for (u,) in db.session.query(ProjectUserRole.user_id).filter(ProjectUserRole.project_id == project.id)}
    out = [u.username for u in users if u and u.id not in ids]
    if out:
        raise _Err(f"Not in project {project.project_code}: {', '.join(out)}", 403)


def _parse_members(raw, creator_id, project=None):
    if not isinstance(raw, list) or not raw:
        raise _Err("Add at least one team member")
    out, seen = [], set()
    for i, m in enumerate(raw, 1):
        if not isinstance(m, dict):
            raise _Err(f"Member {i}: invalid")
        try:
            uid = int(m.get("userId"))
        except (TypeError, ValueError):
            raise _Err(f"Member {i}: pick a user")
        if uid in seen:
            raise _Err(f"Member {i}: added twice")
        seen.add(uid)
        u = User.query.get(uid)
        if not u or u.is_active is False:
            raise _Err(f"Member {i}: user not found or inactive", 404)
        part = (m.get("part") or "").strip()[:2000] or None
        out.append((u, part))
    _check_team([u for u, _ in out], project)
    return out


def _add_members(task, members, actor_id):
    added = []
    last = db.session.query(func.max(MisTaskMember.seq)).filter(MisTaskMember.task_id == task.id).scalar() or 0
    for n, (u, part) in enumerate(members, last + 1):
        m = MisTaskMember(task_id=task.id, user_id=u.id, part=part, added_by=actor_id, seq=n)
        db.session.add(m)
        added.append(m)
        _log(task.id, actor_id, "MEMBER_ADDED", new=u.username, comment=part)
    return added


def _team_task(task_id, user_id, manage=False):
    t = _get_task(task_id)
    if not t.is_team:
        raise _Err("Not a team task")
    if manage:
        if not _can(t, user_id, "EDIT"):
            raise _Err("Only the task creator or a permitted manager can manage the team", 403)
        _require_unlocked(t)
        if t.status == "Cancelled":
            raise _Err("The task is cancelled — restore it first")
    return t


def _part(t, member_id):
    m = MisTaskMember.query.filter_by(id=member_id, task_id=t.id, is_removed=False).first()
    if not m:
        raise _Err("Team member not found", 404)
    return m


def _sync_team_status(t, actor_id):
    """Task status follows the parts (never touches a Cancelled task)."""
    if t.status == "Cancelled":
        return
    parts = t.members.filter_by(is_removed=False).all()
    if parts and all(p.status in ("Done", "Closed") for p in parts) and any(p.status == "Done" for p in parts):
        new = "Done"
    elif any(p.status != "Pending" for p in parts):
        new = "In Progress"
    else:
        new = "To Do"
    if new == t.status:
        return
    now = datetime.utcnow()
    old = t.status
    if new != "To Do":
        t.started_at = t.started_at or min((p.started_at for p in parts if p.started_at), default=now)
    if new == "Done":
        t.completed_at = now
        if t.started_at:
            t.actual_hours = round((now - t.started_at).total_seconds() / 3600, 2)
    else:
        t.completed_at = None
    t.status = new
    _log(t.id, actor_id, "STATUS", old=old, new=new,
         comment="All parts done" if new == "Done" else None)


def _team_set_status(t, user_id, status, comment):
    """Creator / manager: Close (→ Done, open parts Closed), Cancel, or restore a cancelled task."""
    old = t.status
    if old == "Done":
        raise _Err(LOCKED_MSG, 409)
    now = datetime.utcnow()
    if status == "Done":
        if old == "Cancelled":
            raise _Err("Restore the task first")
        parts = t.members.filter_by(is_removed=False).all()
        if not any(p.status == "Done" for p in parts):
            raise _Err("No part is done yet — cancel the task instead")
        for p in parts:
            if p.status in ("Pending", "In Progress"):
                p.status = "Closed"
                _log(t.id, user_id, "PART_CLOSED", new=p.user.username if p.user else None, comment=comment)
        t.status, t.completed_at = "Done", now
        if t.started_at:
            t.actual_hours = round((now - t.started_at).total_seconds() / 3600, 2)
        _log(t.id, user_id, "STATUS", old=old, new="Done", comment=comment or "Closed by creator")
    elif status == "Cancelled":
        if old == "Cancelled":
            return res("Already cancelled", t.to_dict())
        t.status = "Cancelled"
        _log(t.id, user_id, "STATUS", old=old, new="Cancelled", comment=comment)
    elif status == "To Do" and old == "Cancelled":
        t.status = "To Do"
        _log(t.id, user_id, "STATUS", old=old, new="To Do", comment=comment)
        _sync_team_status(t, user_id)
    else:
        raise _Err("A team task can only be closed, cancelled or restored — members move their own parts")
    db.session.commit()
    return res("Status updated", t.to_dict())


@_wrap
def add_team_members(task_id, data, user_id):
    user_id = _uid(user_id)
    t = _team_task(task_id, user_id, manage=True)
    members = _parse_members(data.get("members"), user_id, t.project)
    existing = {m.user_id for m in t.members.filter_by(is_removed=False)}
    dup = [u.username for u, _ in members if u.id in existing]
    if dup:
        raise _Err(f"Already in the team: {', '.join(dup)}", 409)
    added = _add_members(t, members, user_id)
    _sync_team_status(t, user_id)
    db.session.commit()
    _tell_members(t, added, user_id)
    return res(f"{len(added)} member{'s' if len(added) != 1 else ''} added", [m.to_dict() for m in added], 201)


@_wrap
def edit_team_part(task_id, member_id, data, user_id):
    user_id = _uid(user_id)
    t = _team_task(task_id, user_id, manage=True)
    m = _part(t, member_id)
    if data.get("move") in ("up", "down"):               # order of a handover chain
        waiting = [p for p in _parts(t) if p.status == "Pending"]
        if not t.is_sequential or m not in waiting:
            raise _Err("Only a member who has not started can change place")
        was, i = _current_part(t), waiting.index(m)
        j = i + (-1 if data["move"] == "up" else 1)
        if not 0 <= j < len(waiting):
            raise _Err("Already at the end of the waiting members")
        other = waiting[j]
        m.seq, other.seq = other.seq, m.seq
        db.session.flush()
        _log(t.id, user_id, "ORDER_CHANGED", old=other.user.username, new=m.user.username)
        now_first = _current_part(t)
        db.session.commit()
        if now_first is not None and now_first.id != was.id and now_first.user_id != user_id:
            _tell(now_first.user_id, t, "Team task – your turn", user_id, "TEAM_TURN", body=now_first.part)
        return res("Order changed", m.to_dict())
    part = (data.get("part") or "").strip()[:2000] or None
    if part != m.part:
        m.part = part
        _log(t.id, user_id, "PART_UPDATED", new=m.user.username if m.user else None, comment=part)
        db.session.commit()
    return res("Part updated", m.to_dict())


@_wrap
def remove_team_member(task_id, member_id, user_id):
    user_id = _uid(user_id)
    t = _team_task(task_id, user_id, manage=True)
    m = _part(t, member_id)
    if m.status != "Pending":
        raise _Err("Only a member who has not started can be removed")
    if t.members.filter_by(is_removed=False).count() <= 1:
        raise _Err("A team task needs at least one member")
    was = _current_part(t)
    m.is_removed = True
    db.session.flush()
    _log(t.id, user_id, "MEMBER_REMOVED", old=m.user.username if m.user else None)
    _sync_team_status(t, user_id)
    nxt = _hand_over(t, None, user_id) if was is not None and was.id == m.id else None
    db.session.commit()
    if nxt is not None and nxt.user_id != user_id:
        _tell(nxt.user_id, t, "Team task – your turn", user_id, "TEAM_TURN", body=nxt.part)
    return res("Member removed", [])


def _own_part(task_id, member_id, user_id):
    t = _team_task(task_id, user_id)
    m = _part(t, member_id)
    if m.user_id != user_id:
        raise _Err("Only the member can move their own part", 403)
    _require_unlocked(t)
    if t.status == "Cancelled":
        raise _Err("The task is cancelled")
    return t, m


@_wrap
def start_team_part(task_id, member_id, user_id):
    user_id = _uid(user_id)
    t, m = _own_part(task_id, member_id, user_id)
    if m.status != "Pending":
        raise _Err(f"Your part is already {m.status}")
    if not _turn_ok(t, m):
        cur = _current_part(t)
        raise _Err(f"It is not your turn yet. The work is with {cur.user.username if cur.user else 'someone else'}", 409)
    m.status, m.started_at = "In Progress", datetime.utcnow()
    _log(t.id, user_id, "PART_STARTED", new=m.user.username if m.user else None)
    _sync_team_status(t, user_id)
    db.session.commit()
    return res("Your part is started", m.to_dict())


def _finish_part(t, m, note, user_id):
    """In Progress → Done with a note. Returns the member whose turn starts now. Does not commit."""
    note = (note or "").strip()
    if not note:
        raise _Err("Say what you did")
    m.status, m.completed_at, m.completion_note = "Done", datetime.utcnow(), note[:2000]
    _log(t.id, user_id, "PART_DONE", new=m.user.username if m.user else None, comment=m.completion_note)
    _sync_team_status(t, user_id)
    return _hand_over(t, m.user.username if m.user else None, user_id)


@_wrap
def finish_team_part(task_id, member_id, data, user_id):
    user_id = _uid(user_id)
    t, m = _own_part(task_id, member_id, user_id)
    if m.status != "In Progress":
        raise _Err("Start your part first" if m.status == "Pending" else f"Your part is already {m.status}")
    nxt = _finish_part(t, m, data.get("note"), user_id)
    db.session.commit()
    if nxt is not None and nxt.user_id != user_id:
        _tell(nxt.user_id, t, "Team task – your turn", user_id, "TEAM_TURN", body=m.completion_note)
    if t.created_by != user_id:
        _tell(t.created_by, t, "Team part done" if t.status != "Done" else "Team task done",
              user_id, "TEAM_PART_DONE", body=m.completion_note)
    if nxt is not None:
        return res(f"Your part is done. Handed over to {nxt.user.username if nxt.user else 'the next member'}", m.to_dict())
    return res("Team task done — all parts finished" if t.status == "Done" else "Your part is done", m.to_dict())


@_wrap
def assign_next(task_id, data, user_id):
    """The person who has the work names the next person. { userId, part?, finish?, note? }
    finish = my part is done, hand over now (needs note); else the next one is told when I finish.
    A solo or organisation task becomes a handover chain: I am its first member, they are the second."""
    user_id = _uid(user_id)
    t = _get_task(task_id)
    if not _can(t, user_id, "VIEW"):
        raise _Err("You do not have access to this task", 403)
    db.session.refresh(t, with_for_update=True)       # two clicks at once: the second one waits
    _require_unlocked(t)
    if t.status == "Cancelled":
        raise _Err("The task is cancelled")
    person, what = _parse_members([data], user_id, t.project)[0]
    if person.id == user_id:
        raise _Err("Choose another person")
    parts = _parts(t) if t.is_team else []
    me = next((m for m in parts if m.user_id == user_id and m.status in ("Pending", "In Progress")), None)
    if t.is_team and me is None or not t.is_team and t.owner_user_id != user_id:
        raise _Err("Only the person who has the work now can give it to the next person", 403)
    if any(m.user_id == person.id for m in parts):
        raise _Err(f"{person.username} is already in this task", 409)
    finish = bool(data.get("finish"))
    if finish and (me.status if me else t.status) in ("To Do", "Pending"):
        raise _Err("Press Start first, then finish and hand over")

    was_mine = not t.is_team
    if was_mine:
        _accept(t, user_id, "Next person added")
        _close_reschedules(t, user_id, "The task was shared with the next person")
        _stop_clock(t, datetime.utcnow())
        me = MisTaskMember(task_id=t.id, user_id=user_id, added_by=user_id, seq=1, started_at=t.started_at,
                           status="Pending" if t.status == "To Do" else "In Progress")
        db.session.add(me)
        t.is_team = t.is_sequential = True
        parts = [me]
    new = MisTaskMember(task_id=t.id, user_id=person.id, part=what, added_by=user_id)
    db.session.add(new)
    parts.insert(parts.index(me) + 1 if t.is_sequential else len(parts), new)
    for n, m in enumerate(parts, 1):
        m.seq = n
    _log(t.id, user_id, "MEMBER_ADDED", new=person.username, comment=what)
    db.session.flush()
    if finish:
        _finish_part(t, me, data.get("note"), user_id)
    else:
        _sync_team_status(t, user_id)
    db.session.commit()

    if finish and t.is_sequential:
        _tell(person.id, t, "Team task – your turn", user_id, "TEAM_TURN", body=what or me.completion_note)
    else:
        _tell_members(t, [new], user_id)
    for boss in {t.created_by, t.assigned_by} - {None, user_id, person.id}:
        _tell(boss, t, f"{'Handed over to' if finish else 'Next person:'} {person.username}", user_id, "TEAM_PART_DONE",
              body=me.completion_note)
    return res(f"Handed over to {person.username}" if finish else f"{person.username} is next. They are told when you finish"
               if t.is_sequential else f"{person.username} is added", t.to_dict())


@_wrap
def send_back_team_part(task_id, member_id, data, user_id):
    user_id = _uid(user_id)
    t = _team_task(task_id, user_id, manage=True)
    m = _part(t, member_id)
    if m.status != "Done":
        raise _Err("Only a Done part can be sent back")
    reason = (data.get("reason") or "").strip()
    if not reason:
        raise _Err("Say what must be redone")
    if t.is_sequential:                                   # the chain goes back to this member; later ones wait again
        later = [p for p in _parts(t) if (p.seq, p.id) > (m.seq, m.id)]
        if any(p.status == "Done" for p in later):
            raise _Err("Someone after this member has already finished. Send the latest finished part back first")
        for p in later:
            if p.status == "In Progress":
                p.status, p.started_at = "Pending", None
    m.status, m.completed_at = "In Progress", None
    m.rework_count = (m.rework_count or 0) + 1
    _log(t.id, user_id, "PART_SENT_BACK", new=m.user.username if m.user else None, comment=reason[:2000])
    _sync_team_status(t, user_id)
    db.session.commit()
    if m.user_id != user_id:
        _tell(m.user_id, t, "Your part was sent back", user_id, "TEAM_PART_SENT_BACK", body=reason)
    return res("Part sent back", m.to_dict())


def _with_team_summary(rows, user_id):
    """List rows of team tasks get teamSize / teamDone / myPartStatus."""
    ids = [r["id"] for r in rows if r.get("isTeam")]
    if not ids:
        return rows
    parts = MisTaskMember.query.filter(MisTaskMember.task_id.in_(ids), MisTaskMember.is_removed.is_(False)).all()
    by_task = {}
    for p in parts:
        by_task.setdefault(p.task_id, []).append(p)
    for ps in by_task.values():
        ps.sort(key=lambda p: (p.seq or 0, p.id))
    for r in rows:
        if not r.get("isTeam"):
            continue
        ps = by_task.get(r["id"], [])
        r["teamSize"] = len(ps)
        r["teamDone"] = sum(1 for p in ps if p.status == "Done")
        r["teamNames"] = [p.user.username for p in ps if p.user]
        mine = next((p for p in ps if p.user_id == user_id), None)
        r["myPartStatus"] = mine.status if mine else None
        r["myPartId"] = mine.id if mine else None
        r["myPartStartedAt"] = _d(mine.started_at) if mine else None
        r["myPartCompletedAt"] = _d(mine.completed_at) if mine else None
        cur = next((p for p in ps if p.status in ("Pending", "In Progress")), None) if r.get("isSequential") else None
        r["withName"] = cur.user.username if cur and cur.user else None          # handover chain: who has the work now
        r["myPartWaiting"] = bool(mine and cur and mine.status == "Pending" and mine.id != cur.id)
    return rows


# ─────────────────────────────── working hours / overtime ──────────────

@_wrap
def continue_overtime(task_id, user_id):
    """'Yes, continue as overtime' on the end-of-day prompt: the running clock goes on after office
    end and that time is counted as overtime. The session so far is closed first so its break /
    before-hours time is not counted as overtime."""
    user_id = _uid(user_id)
    t = _get_task(task_id)
    if not _can(t, user_id, "EDIT"):
        raise _Err("You do not have permission to change this task", 403)
    if t.is_team or t.status != "In Progress" or not t.run_started_at:
        raise _Err("Only a running task can continue as overtime")
    if t.run_overtime:
        return res("Already on overtime", t.to_dict())
    now = datetime.utcnow()
    _stop_clock(t, now)
    t.run_started_at, t.run_overtime = now, True
    _log(t.id, user_id, "OVERTIME", new="on", comment="Continued after working hours as overtime")
    db.session.commit()
    return res("Overtime on — the clock keeps counting after working hours", t.to_dict())


@_wrap
def get_work_hours(user_id):
    user_id = _uid(user_id)
    cal = wh.calendar()
    now = datetime.utcnow()
    end = cal.end_today_utc(now)
    return res("ok", {**wh.get_settings(), "canEdit": wh.can_manage(user_id), "stateNow": cal.state(now),
                      "endTodayUtc": end.isoformat() + "Z" if end else None})


@_wrap
def save_work_hours(data, user_id):
    user_id = _uid(user_id)
    if not wh.can_manage(user_id):
        raise _Err("Only Task Dashboard editors can set the overtime rules", 403)
    now = wh.get_settings()
    if any(k in data and (data[k] or None) != now[k] for k in wh.OFFICE_KEYS):
        raise _Err("Office start, end and lunch are set by HR on Leave › Settings", 403)
    st = wh.save_settings({k: v for k, v in data.items() if k not in wh.OFFICE_KEYS}, user_id)
    return res("Overtime rules saved", st)


def auto_tick(now=None):
    """Scheduler (every few minutes). For every running task clock:
      * reminder shortly before office end — "work left? continue as overtime" (once a day per task);
      * not on overtime and working hours are over → pause it (On Hold);
      * on overtime past the company overtime limit → pause it.
    Returns (reminded, paused)."""
    from app.utils import runtime_store
    now = now or datetime.utcnow()
    cal = wh.calendar()
    st = cal.settings
    state = cal.state(now)
    end = cal.end_today_utc(now)
    remind_from = end - timedelta(minutes=st["reminderMinutes"]) if end else None
    reminded, paused, to_remind = 0, 0, []

    running = MisTask.query.filter(MisTask.run_started_at.isnot(None), MisTask.is_deleted.is_(False),
                                   MisTask.is_team.is_(False)).all()
    for t in running:
        if t.run_overtime:
            after = wh.split_seconds(t.run_started_at, now, cal)[1]
            if after >= st["overtimeMaxHours"] * 3600:
                _set_status(t, "On Hold")
                _log(t.id, t.owner_user_id, "AUTO_PAUSED", old="In Progress", new="On Hold",
                     comment=f"Overtime limit of {st['overtimeMaxHours']:g} h reached — clock stopped")
                paused += 1
            continue
        if state == "after":
            _set_status(t, "On Hold")
            _log(t.id, t.owner_user_id, "AUTO_PAUSED", old="In Progress", new="On Hold",
                 comment="Working hours ended — clock stopped (overtime was not started)")
            paused += 1
        elif state in ("office", "break") and remind_from and remind_from <= now < end:
            to_remind.append(t)
    db.session.commit()

    if to_remind:
        from app.modules.communication.chatting.notification_service import push_notification
        end_txt = st["end"]
        for t in to_remind:
            key = f"mis_ot_remind:{t.id}:{now.date().isoformat()}"
            if not runtime_store.claim(key, 26 * 3600, owner="mis"):
                continue
            try:
                push_notification(
                    t.owner_user_id, "mis_overtime_prompt",
                    f"Working hours end at {end_txt}",
                    f"{t.task_code} '{t.title[:60]}' is still running. Work left? Continue as overtime, "
                    f"or the clock stops at {end_txt}.",
                    {"taskId": t.id, "uuid": t.task_uuid, "link": f"/task-management/todo?task={t.task_uuid}"})
                reminded += 1
            except Exception:
                db.session.rollback()
                log.warning("overtime reminder failed for task %s", t.id, exc_info=True)
    return reminded, paused


# ─────────────────────────────── dashboard ─────────────────────────────

@_wrap
def dashboard(args, user_id):
    """Task Dashboard (mis_task_dashboard.VIEW): per person — open / running / overdue now, and for
    the month: done, Effort / Result / Productive Hour Ratio, worked and overtime hours."""
    user_id = _uid(user_id)
    if not wh.can_view_dashboard(user_id):
        raise _Err("You do not have access to the Task Dashboard", 403)
    try:
        y, m = (int(x) for x in (args.get("month") or date.today().strftime("%Y-%m")).split("-")[:2])
        m_start = datetime(y, m, 1)
    except ValueError:
        raise _Err("month must be YYYY-MM")
    m_end = datetime(y + (m == 12), m % 12 + 1, 1)
    today = date.today()
    now = datetime.utcnow()
    cal = wh.calendar()

    q = _scoped_query(user_id, "all", args.get("projectCode"))
    q = q.filter(MisTask.is_team.is_(False))
    open_rows = q.filter(MisTask.status.in_(OPEN_STATUSES)).all()
    done_rows = q.filter(MisTask.status == "Done", MisTask.completed_at >= m_start,
                         MisTask.completed_at < m_end).all()

    people = {}

    def person(t):
        p = people.get(t.owner_user_id)
        if p is None:
            p = people[t.owner_user_id] = {
                "userId": t.owner_user_id, "name": t.owner.username if t.owner else None,
                "empCode": t.owner.emp_code if t.owner else None,
                "open": 0, "inProgress": 0, "overdue": 0, "running": None, "done": 0, "_done": []}
        return p

    running = []
    for t in open_rows:
        p = person(t)
        p["open"] += 1
        if t.status == "In Progress":
            p["inProgress"] += 1
        if t.is_overdue(today):
            p["overdue"] += 1
        if t.run_started_at:
            row = {"id": t.id, "uuid": t.task_uuid, "taskCode": t.task_code, "title": t.title,
                   "ownerName": p["name"], "projectCode": t.project.project_code if t.project else None,
                   "workedSeconds": t.live_worked_seconds(now, cal),
                   "overtimeSeconds": t.live_overtime_seconds(now, cal),
                   "clockState": t.clock_state(now, cal), "estimatedHours":
                       float(t.estimated_hours) if t.estimated_hours is not None else None}
            p["running"] = row
            running.append(row)
    for t in done_rows:
        p = person(t)
        p["done"] += 1
        p["_done"].append(t)

    rows = []
    for p in people.values():
        sm = score_summary(p.pop("_done"), now)
        rows.append({**p, "effortScore": sm["effortScore"], "resultScore": sm["resultScore"],
                     "productiveRatio": sm["productiveRatio"], "workedHours": sm["productiveHours"],
                     "overtimeHours": sm["overtimeHours"]})
    rows.sort(key=lambda r: (-(r["overdue"]), -(r["open"]), (r["name"] or "").lower()))

    total = score_summary(done_rows, now)
    return res("ok", {
        "month": f"{y:04d}-{m:02d}",
        "totals": {
            "people": len(rows), "open": len(open_rows),
            "inProgress": sum(r["inProgress"] for r in rows),
            "overdue": sum(r["overdue"] for r in rows), "running": len(running),
            "done": len(done_rows), **total,
        },
        "people": rows,
        "running": running,
        "workHours": wh.get_settings(),
        "canSetHours": wh.can_manage(user_id),
    })

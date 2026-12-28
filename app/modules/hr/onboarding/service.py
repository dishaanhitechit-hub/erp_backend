from datetime import date, timedelta

from flask_jwt_extended import get_jwt_identity
from sqlalchemy import func

from app.utils.date_utils import created_ts_db
from app.extensions import db
from app.response import res
from app.models.onboarding import OnboardingTask, DEFAULT_TASKS, CATEGORY_PLAN
from app.models.employee import Employee
from app.modules.hr.access import in_hr

TASK_STATUSES = ("Pending", "Done", "NA")


def _user_name():
    from app.models.user import User
    try:
        uid = get_jwt_identity()
        u = User.query.get(int(uid)) if uid else None
        return u.username if u else None
    except Exception:
        return None


def _summary(tasks):
    today = date.today()
    total = len(tasks)
    closed = sum(1 for t in tasks if t.status in ("Done", "NA"))
    open_tasks = [t for t in tasks if t.status == "Pending"]
    overdue = sum(1 for t in open_tasks if t.due_date and t.due_date < today)
    next_due = min((t.due_date for t in open_tasks if t.due_date), default=None)
    if total and closed == total:
        status = "Completed"
    elif overdue:
        status = "Overdue"
    elif closed:
        status = "In Progress"
    else:
        status = "Not Started"
    return {
        "total_tasks": total,
        "done_tasks": closed,
        "pending_tasks": len(open_tasks),
        "overdue_tasks": overdue,
        "next_due": str(next_due) if next_due else None,
        "progress_pct": round((closed / total) * 100) if total else 0,
        "onboarding_status": status,
    }


def _emp_brief(emp):
    return {
        "id": emp.id,
        "emp_code": emp.emp_code,
        "full_name": emp.full_name,
        "designation": emp.designation,
        "department": emp.department,
        "work_location": emp.work_location,
        "date_of_joining": str(emp.date_of_joining) if emp.date_of_joining else None,
        "employee_status": emp.employee_status,
        "reporting_manager": emp.reporting_manager.username if emp.reporting_manager else None,
    }


def get_onboarding_list(data):
    search = (data.get("search") or "").strip()
    q = Employee.query.filter(Employee.id.in_(db.session.query(OnboardingTask.employee_id)))
    if search:
        q = q.filter(db.or_(Employee.full_name.ilike(f"%{search}%"), Employee.emp_code.ilike(f"%{search}%")))

    employees = q.order_by(Employee.date_of_joining.desc().nullslast()).all()
    by_emp = {}
    for t in OnboardingTask.query.filter(OnboardingTask.employee_id.in_([e.id for e in employees])).all():
        by_emp.setdefault(t.employee_id, []).append(t)

    result = []
    for emp in employees:
        tasks = by_emp.get(emp.id, [])
        row = {**_emp_brief(emp), **_summary(tasks)}
        # onboarding started = first task created (Postgres now(), DB time zone)
        row["createdTs"] = created_ts_db(min((t.created_at for t in tasks if t.created_at), default=None))
        result.append(row)
    return res("ok", result)


def get_pending_start():
    """Active employees who have no onboarding checklist yet (newest joiners first)."""
    started = db.session.query(OnboardingTask.employee_id)
    emps = (Employee.query.filter(~Employee.id.in_(started))
            .filter(db.or_(Employee.employee_status.is_(None), Employee.employee_status != "Inactive"))
            .order_by(Employee.date_of_joining.desc().nullslast(), Employee.id.desc()).all())
    return res("ok", [_emp_brief(e) for e in emps])


def get_ready_to_join():
    """Candidates who accepted the appointment letter but aren't in onboarding yet: still at Offer,
    or marked Joined earlier without the employee record being made."""
    from app.models.hr_letter import HrLetter
    from app.models.recruitment import Candidate
    from app.modules.hr.recruitment.service import _check_move, employee_by_email

    out = []
    accepted = (HrLetter.query.join(Candidate, Candidate.id == HrLetter.candidate_id)
                .filter(HrLetter.letter_type == "appointment", HrLetter.status == "Accepted",
                        Candidate.stage.in_(["Offer", "Joined"]))
                .order_by(HrLetter.id.desc()).all())
    seen = set()
    for l in accepted:
        c = l.candidate
        if c.id in seen:
            continue
        seen.add(c.id)
        if c.stage == "Joined" and (any(x.employee_id for x in c.letters) or employee_by_email(c)):
            continue
        d = l.details_dict
        out.append({
            "candidate_id": c.id, "letter_id": l.id, "ref_no": l.ref_no,
            "full_name": d.get("name") or c.name, "designation": d.get("position"),
            "department": d.get("department"), "date_of_joining": d.get("date_of_joining"),
            "accepted_at": created_ts_db(l.responded_at),
            "blocked": _check_move(c, "Joined", None, None) if c.stage == "Offer" else None,
        })
    return res("ok", out)


def join_candidate(candidate_id, data):
    """Mark the candidate Joined, make the employee record and start the checklist, in one step."""
    from app.models.hr_letter import HrLetter
    from app.models.recruitment import Candidate
    from app.modules.hr.recruitment.service import _apply_move, _check_move, start_joining

    joined_on = data.get("date_of_joining") or None
    if joined_on:
        try:
            joined_on = date.fromisoformat(str(joined_on)[:10])
        except ValueError:
            return res("Enter a valid date of joining.", {}, 400)
    # locked, so a double click can't make two employees
    c = Candidate.query.filter_by(id=candidate_id).with_for_update().first()
    if not c:
        return res("Candidate not found", {}, 404)
    if not HrLetter.query.filter_by(candidate_id=c.id, letter_type="appointment", status="Accepted").first():
        return res("Record the acceptance on the appointment letter first.", {}, 400)
    if c.stage == "Joined":
        if any(l.employee_id for l in c.letters):
            return res(f"{c.name} is already in onboarding.", {}, 400)
    else:
        problem = _check_move(c, "Joined", None, None)
        if problem:
            return res(problem, {}, 400)
        _apply_move(c, "Joined", remarks="Marked joined from Onboarding", user=_user_name())
    emp = start_joining(c, joined_on)
    db.session.commit()
    return res(f"{c.name} joined as {emp.emp_code}, onboarding started", {"employee_id": emp.id}, 201)


def _may_do(task):
    """HR does every task. Others only those that are not HR's and not named to somebody else."""
    if in_hr():
        return True
    owner = (task.owner or "").strip()
    if not owner or owner.upper() == "HR":
        return False
    from app.models.user import User
    return owner == _user_name() or not User.query.filter(func.lower(User.username) == owner.lower()).first()


def get_employee_tasks(emp_id):
    emp = Employee.query.get(emp_id)
    if not emp:
        return res("Employee not found", {}, 404)

    tasks = OnboardingTask.query.filter_by(employee_id=emp_id).order_by(OnboardingTask.id).all()
    order = list(CATEGORY_PLAN.keys())
    tasks.sort(key=lambda t: (order.index(t.category) if t.category in order else len(order), t.category or "", t.id))
    today = date.today()

    rows = []
    for t in tasks:
        d = t.to_dict()
        d["can_do"] = _may_do(t)
        d["overdue"] = bool(t.status == "Pending" and t.due_date and t.due_date < today)
        rows.append(d)

    return res("ok", {"employee": _emp_brief(emp), "tasks": rows, "summary": _summary(tasks)})


def init_onboarding(emp_id, data):
    emp = Employee.query.get(emp_id)
    if not emp:
        return res("Employee not found", {}, 404)
    if OnboardingTask.query.filter_by(employee_id=emp_id).first():
        return res("Onboarding has already been started for this employee", {}, 400)

    base = emp.date_of_joining or date.today()
    manager = emp.reporting_manager.username if emp.reporting_manager else None
    task_list = data.get("tasks") or DEFAULT_TASKS
    for item in task_list:
        if isinstance(item, (list, tuple)):
            cat, name = item[0], item[1]
        else:
            cat, name = item.get("category", "General"), item.get("task_name", "")
        days, owner = CATEGORY_PLAN.get(cat, (7, "HR"))
        if owner == "Reporting Manager" and manager:
            owner = manager
        db.session.add(OnboardingTask(
            employee_id=emp_id, category=cat, task_name=name, status="Pending",
            due_date=base + timedelta(days=days), owner=owner,
        ))
    db.session.commit()
    return get_employee_tasks(emp_id)


def update_task(task_id, data):
    task = OnboardingTask.query.get(task_id)
    if not task:
        return res("Task not found", {}, 404)
    if not _may_do(task):
        return res("This task belongs to HR or to somebody else", {}, 403)
    if not in_hr():
        data = {k: v for k, v in data.items() if k in ("status", "notes")}

    if "status" in data:
        if data["status"] not in TASK_STATUSES:
            return res("Status must be Pending, Done or NA", {}, 400)
        if data["status"] == "NA" and not (data.get("notes") or task.notes):
            return res("Write a remark when a task is not applicable", {}, 400)
        task.status = data["status"]
        if data["status"] in ("Done", "NA"):
            task.completed_at = func.now()
            task.done_by = _user_name()
        else:
            task.completed_at = None
            task.done_by = None

    for f in ("notes", "owner", "task_name", "category"):
        if f in data:
            setattr(task, f, (data[f] or "").strip() or None)
    if "due_date" in data:
        task.due_date = data["due_date"] or None

    db.session.commit()
    return res("Task updated", task.to_dict())


def add_task(emp_id, data):
    emp = Employee.query.get(emp_id)
    if not emp:
        return res("Employee not found", {}, 404)
    name = (data.get("task_name") or "").strip()
    if not name:
        return res("Task name is required", {}, 400)

    task = OnboardingTask(
        employee_id=emp_id,
        category=data.get("category") or "General",
        task_name=name,
        status="Pending",
        due_date=data.get("due_date") or None,
        owner=(data.get("owner") or "").strip() or None,
        notes=data.get("notes"),
    )
    db.session.add(task)
    db.session.commit()
    return res("Task added", task.to_dict(), 201)


def delete_task(task_id):
    task = OnboardingTask.query.get(task_id)
    if not task:
        return res("Task not found", {}, 404)
    if task.status != "Pending":
        return res("Only a pending task can be removed — set it back to Pending first", {}, 400)
    db.session.delete(task)
    db.session.commit()
    return res("Task removed", {})


def get_onboarding_stats():
    by_emp = {}
    for t in OnboardingTask.query.all():
        by_emp.setdefault(t.employee_id, []).append(t)
    counts = {"Completed": 0, "In Progress": 0, "Not Started": 0, "Overdue": 0}
    for tasks in by_emp.values():
        counts[_summary(tasks)["onboarding_status"]] += 1
    return res("ok", {
        "total_onboarding": len(by_emp),
        "completed": counts["Completed"],
        "in_progress": counts["In Progress"],
        "pending": counts["Not Started"],
        "overdue": counts["Overdue"],
    })

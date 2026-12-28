from app.extensions import db
from app.response import res
from app.models.performanceModel import PerformanceReview, DisciplineCase
from app.models.employee import Employee
from app.modules.hr.access import OWN, in_hr, is_own
import uuid
from datetime import date


def _team():
    """Employees whose reviews this person works on: None = everybody (HR), else those reporting to them."""
    if in_hr():
        return None
    from app.modules.hr.timeoff.common import uid
    return {i for (i,) in db.session.query(Employee.id).filter(Employee.reporting_manager_id == uid()) if not is_own(i)}


def _mine_only(q, model):
    team = _team()
    return q if team is None else q.filter(model.employee_id.in_(team or {0}))


def _refused(employee_id):
    if is_own(employee_id):
        return res(OWN, {}, 403)
    team = _team()
    try:
        ok = team is None or int(employee_id) in team
    except (TypeError, ValueError):
        ok = False
    return None if ok else res("You can do this only for people who report to you", {}, 403)


def people():
    """Who a review or a case can be written for: everybody for HR, else the person's own team."""
    q = Employee.query.filter(db.or_(Employee.employee_status.is_(None), Employee.employee_status != "Inactive"))
    team = _team()
    if team is not None:
        q = q.filter(Employee.id.in_(team or {0}))
    rows = q.order_by(Employee.full_name).all()
    if team is None:
        from app.modules.hr.timeoff.common import employee_of_user, uid
        me = employee_of_user(uid())
        rows = [e for e in rows if not me or e.id != me.id]
    return res("ok", [{"id": e.id, "full_name": e.full_name, "emp_code": e.emp_code} for e in rows])


def get_reviews(data):
    q = _mine_only(PerformanceReview.query, PerformanceReview)
    search = data.get("search", "").strip()
    status = data.get("status", "").strip()
    dept = data.get("department", "").strip()
    employee_id = data.get("employee_id")

    if employee_id:
        q = q.filter(PerformanceReview.employee_id == int(employee_id))

    if search or dept:
        q = q.join(Employee, PerformanceReview.employee_id == Employee.id)
        if search:
            q = q.filter(
                db.or_(
                    Employee.full_name.ilike(f"%{search}%"),
                    Employee.emp_code.ilike(f"%{search}%"),
                )
            )
        if dept:
            q = q.filter(Employee.department == dept)
    if status:
        q = q.filter(PerformanceReview.status == status)

    reviews = q.order_by(PerformanceReview.created_at.desc()).all()
    return res("ok", [r.to_dict() for r in reviews])


def get_review(review_id):
    review = PerformanceReview.query.get(review_id)
    if not review:
        return res("Review not found", {}, 404)
    team = _team()
    if team is not None and review.employee_id not in team:
        return _refused(review.employee_id)
    return res("ok", review.to_dict())


def create_review(data):
    if not data.get("employee_id"):
        return res("employee_id is required", {}, 400)
    refused = _refused(data["employee_id"])
    if refused:
        return refused

    review = PerformanceReview(
        employee_id=data["employee_id"],
        cycle_name=data.get("cycle_name"),
        rating=data.get("rating"),
        goals_completion_pct=data.get("goals_completion_pct"),
        status=data.get("status", "Pending"),
        reviewer_id=data.get("reviewer_id"),
        next_review_date=data.get("next_review_date"),
        pip_active=data.get("pip_active", False),
        notes=data.get("notes"),
    )
    db.session.add(review)
    db.session.commit()
    return res("Review created", review.to_dict(), 201)


def update_review(review_id, data):
    review = PerformanceReview.query.get(review_id)
    if not review:
        return res("Review not found", {}, 404)
    refused = _refused(review.employee_id)
    if refused:
        return refused

    for f in ["cycle_name", "rating", "goals_completion_pct", "status",
              "reviewer_id", "next_review_date", "pip_active", "notes"]:
        if f in data:
            setattr(review, f, data[f])

    db.session.commit()
    return res("Review updated", review.to_dict())


def get_review_stats():
    q = _mine_only(PerformanceReview.query, PerformanceReview)
    total = q.count()
    completed = q.filter_by(status="Completed").count()
    pending = q.filter_by(status="Pending").count()
    overdue = q.filter_by(status="Overdue").count()
    pip = q.filter_by(pip_active=True).count()

    rating_dist = {str(i): q.filter(
        db.cast(PerformanceReview.rating, db.Integer) == i
    ).count() for i in range(1, 6)}

    return res("ok", {
        "total": total,
        "completed": completed,
        "pending": pending,
        "overdue": overdue,
        "pip_active": pip,
        "rating_distribution": rating_dist,
    })


def get_discipline_cases(data):
    q = _mine_only(DisciplineCase.query, DisciplineCase)
    search = data.get("search", "").strip()
    severity = data.get("severity", "").strip()
    status = data.get("status", "").strip()
    employee_id = data.get("employee_id")

    if employee_id:
        q = q.filter(DisciplineCase.employee_id == int(employee_id))

    if search:
        q = q.join(Employee, DisciplineCase.employee_id == Employee.id).filter(
            db.or_(
                Employee.full_name.ilike(f"%{search}%"),
                DisciplineCase.case_code.ilike(f"%{search}%"),
            )
        )
    if severity:
        q = q.filter(DisciplineCase.severity == severity)
    if status:
        q = q.filter(DisciplineCase.status == status)

    cases = q.order_by(DisciplineCase.created_at.desc()).all()
    return res("ok", [c.to_dict() for c in cases])


def create_discipline_case(data):
    if not data.get("employee_id"):
        return res("employee_id is required", {}, 400)
    refused = _refused(data["employee_id"])
    if refused:
        return refused

    case_code = f"DC-{date.today().year}-{str(uuid.uuid4())[:6].upper()}"
    case = DisciplineCase(
        case_code=case_code,
        employee_id=data["employee_id"],
        incident_type=data.get("incident_type"),
        severity=data.get("severity", "Low"),
        incident_date=data.get("incident_date"),
        action_taken=data.get("action_taken"),
        status=data.get("status", "Active"),
        description=data.get("description"),
    )
    db.session.add(case)
    db.session.commit()
    return res("Discipline case created", case.to_dict(), 201)


def update_discipline_case(case_id, data):
    case = DisciplineCase.query.get(case_id)
    if not case:
        return res("Case not found", {}, 404)
    refused = _refused(case.employee_id)
    if refused:
        return refused

    for f in ["incident_type", "severity", "incident_date",
              "action_taken", "status", "description"]:
        if f in data:
            setattr(case, f, data[f])

    db.session.commit()
    return res("Case updated", case.to_dict())


def get_discipline_stats():
    q = _mine_only(DisciplineCase.query, DisciplineCase)
    total = q.count()
    active = q.filter_by(status="Active").count()
    resolved = q.filter_by(status="Resolved").count()
    pip = q.filter_by(status="PIP Active").count()
    critical = q.filter_by(severity="Critical").count()
    return res("ok", {
        "total": total,
        "active": active,
        "resolved": resolved,
        "pip_active": pip,
        "critical": critical,
    })

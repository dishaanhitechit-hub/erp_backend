"""
User (ERP login) <-> Employee (HR record): one shared link, kept from both sides.

    employees.user_id      the link (unique: one login per employee, one employee per login)
    users.employee_opt_out the login deliberately has no employee (outside staff, test / system
                           logins); the sync never links or creates one for it

Either side can exist alone: an employee without a login (site labour, someone who left) or a
login without an employee (opt-out). Unlinking never deletes the other record.
"""
from sqlalchemy import func

from app.extensions import db
from app.models.employee import Employee
from app.models.user import User


class LinkError(Exception):
    """A link that cannot be made; the message is shown to the user as is (409)."""


def employee_of(user):
    """The employee explicitly linked to this login, or None."""
    if not user or not user.id:
        return None
    return Employee.query.filter_by(user_id=user.id).first()


def user_brief(u):
    if not u:
        return None
    return {"id": u.id, "username": u.username, "emp_code": u.emp_code, "email": u.email,
            "login_username": u.login_username, "is_active": bool(u.is_active)}


def employee_brief(e):
    if not e:
        return None
    return {"id": e.id, "emp_code": e.emp_code, "full_name": e.full_name, "designation": e.designation,
            "department": e.department, "employee_status": e.employee_status}


def link(user, emp):
    """Link login and employee. Both must be free (or already linked to each other)."""
    if emp.user_id and emp.user_id != user.id:
        other = User.query.get(emp.user_id)
        raise LinkError(f"{emp.full_name} ({emp.emp_code}) is already linked to login "
                        f"{other.username if other else emp.user_id}")
    current = employee_of(user)
    if current and current.id != emp.id:
        raise LinkError(f"Login {user.username} is already linked to {current.full_name} ({current.emp_code}). "
                        f"Unlink it first.")
    emp.user_id = user.id
    user.employee_opt_out = False
    _personal_to_employee(user, emp)


def _personal_to_employee(user, emp):
    """Date of birth and gender live on the employee from now on; HR's own values win."""
    emp.date_of_birth = emp.date_of_birth or user.date_of_birth
    emp.gender = emp.gender or user.gender
    user.date_of_birth = user.gender = None


def _personal_to_user(user, emp):
    """The login keeps its date of birth and gender when it loses its employee record."""
    user.date_of_birth, user.gender = emp.date_of_birth, emp.gender


def unlink_user(user):
    """Login keeps working without an employee; the sync will leave it alone from now on."""
    e = employee_of(user)
    if e:
        _personal_to_user(user, e)
        e.user_id = None
    user.employee_opt_out = True
    return e


def unlink_employee(emp):
    """Employee stays without a login; that login is not re-linked or given a new employee by the sync."""
    u = User.query.get(emp.user_id) if emp.user_id else None
    emp.user_id = None
    if u:
        _personal_to_user(u, emp)
        u.employee_opt_out = True
    return u


def _code_owner(code):
    if not code:
        return None
    return Employee.query.filter(func.upper(Employee.emp_code) == code.strip().upper()).first()


def match_for(user):
    """An existing, unlinked employee that is clearly this login: same employee code, else the only one with
    the same e-mail. Returns (employee, how) or (None, None)."""
    code = (user.emp_code or "").strip()
    e = _code_owner(code)
    if e and not e.user_id:
        return e, "code"
    if user.email:
        mail = user.email.strip().lower()
        rows = (Employee.query.filter(Employee.user_id.is_(None))
                .filter(db.or_(func.lower(Employee.work_email) == mail, func.lower(Employee.personal_email) == mail))
                .limit(2).all())
        if len(rows) == 1:
            return rows[0], "email"
    return None, None


def create_employee_for(user):
    """New employee record from a login. Uses the login's employee code; refuses when that code already
    belongs to an employee linked to someone else (HR must sort out which person it is)."""
    code = (user.emp_code or "").strip()
    owner = _code_owner(code)
    if owner:
        if owner.user_id and owner.user_id != user.id:
            other = User.query.get(owner.user_id)
            raise LinkError(f"Employee code {code} already belongs to {owner.full_name}, linked to login "
                            f"{other.username if other else owner.user_id}. Link this login to an existing "
                            f"employee or choose 'No employee record'.")
        link(user, owner)
        return owner, False
    if not code:
        from app.modules.hr.recruitment.service import next_emp_code
        code = next_emp_code()
    e = Employee(
        emp_code=code,
        full_name=(user.username or code).strip(),
        work_email=user.email,
        personal_mobile=user.mobile,
        employee_status="Active" if user.is_active else "Inactive",
        user_id=user.id,
    )
    db.session.add(e)
    user.employee_opt_out = False
    _personal_to_employee(user, e)
    db.session.flush()
    return e, True


def apply_choice(user, choice, employee_id=None):
    """The 'Employee record' choice on the user form.
        new       create an employee from this login (or link the unlinked one with the same code)
        existing  link to employee_id from the employee directory
        none      no employee record (unlinks the current one, if any)
        keep      leave as is
    Raises LinkError. Caller commits."""
    choice = (choice or "keep").strip().lower()
    if choice == "keep":
        return employee_of(user)
    if choice == "none":
        unlink_user(user)
        return None
    if choice == "existing":
        if not employee_id:
            raise LinkError("Pick the employee from the employee directory")
        emp = Employee.query.get(int(employee_id))
        if not emp:
            raise LinkError("Employee not found")
        cur = employee_of(user)
        if cur and cur.id != emp.id:
            cur.user_id = None
        link(user, emp)
        return emp
    if choice == "new":
        cur = employee_of(user)
        if cur:
            return cur
        emp, _ = create_employee_for(user)
        return emp
    raise LinkError(f"Unknown employee choice '{choice}'")


def free_employees(search=None, limit=500):
    """Employees with no login yet: the 'pick from employee directory' list on the user form."""
    q = Employee.query.filter(Employee.user_id.is_(None))
    if search:
        s = f"%{search.strip()}%"
        q = q.filter(db.or_(Employee.full_name.ilike(s), Employee.emp_code.ilike(s)))
    rows = q.order_by(Employee.full_name).limit(limit).all()
    out = []
    for e in rows:
        d = employee_brief(e)
        d.update({"work_email": e.work_email, "personal_email": e.personal_email,
                  "mobile": e.personal_mobile, "gender": e.gender,
                  "date_of_birth": e.date_of_birth.isoformat() if e.date_of_birth else None})
        out.append(d)
    return out


def free_users():
    """Logins with no employee: the 'link a login' list on the employee side."""
    linked = db.session.query(Employee.user_id).filter(Employee.user_id.isnot(None))
    rows = User.query.filter(~User.id.in_(linked)).order_by(User.username).all()
    return [dict(user_brief(u), employee_opt_out=bool(u.employee_opt_out)) for u in rows]


def links_by_user(user_ids=None):
    """{user_id: employee} for many logins at once (user list screen)."""
    q = Employee.query.filter(Employee.user_id.isnot(None))
    if user_ids is not None:
        q = q.filter(Employee.user_id.in_(list(user_ids) or [0]))
    return {e.user_id: e for e in q.all()}


def sync(apply=False):
    """Two-way backfill. For every login that is not opted out and has no employee:
         1. link the unlinked employee with the same code (else the only one with the same e-mail)
         2. otherwise create an employee from the login
       Code clashes (code already used by an employee linked to another login) are reported, not guessed.
       Employees without a login are only reported: a login needs a password and a role, so HR / admin
       creates it from the user form ('pick from employee directory').
       apply=False makes no change (dry run)."""
    report = {"linked": [], "created": [], "conflicts": [], "already_linked": 0, "opted_out": [],
              "employees_without_login": []}
    sp = db.session.begin_nested()
    try:
        for u in User.query.order_by(User.id).all():
            if u.employee_opt_out:
                report["opted_out"].append(user_brief(u))
                continue
            if employee_of(u):
                report["already_linked"] += 1
                continue
            e, how = match_for(u)
            try:
                if e:
                    link(u, e)
                    db.session.flush()
                    report["linked"].append({"user": user_brief(u), "employee": employee_brief(e), "by": how})
                else:
                    e, made = create_employee_for(u)
                    key = "created" if made else "linked"
                    item = {"user": user_brief(u), "employee": employee_brief(e)}
                    if not made:
                        item["by"] = "code"
                    report[key].append(item)
            except LinkError as err:
                report["conflicts"].append({"user": user_brief(u), "reason": str(err)})
        report["employees_without_login"] = [employee_brief(e) for e in
                                             Employee.query.filter(Employee.user_id.is_(None))
                                             .order_by(Employee.emp_code).all()]
        if apply:
            sp.commit()
            db.session.commit()
        else:
            sp.rollback()
    except Exception:
        sp.rollback()
        raise
    report["applied"] = bool(apply)
    report["counts"] = {k: (len(v) if isinstance(v, list) else v) for k, v in report.items()
                        if k not in ("applied",)}
    return report

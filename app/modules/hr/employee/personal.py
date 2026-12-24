"""
Date of birth and gender of a login, kept in ONE place:

    login with an employee record    employees.date_of_birth / employees.gender (HR's record)
    login without one                users.date_of_birth / users.gender

Everything that reads or writes them for a login goes through here. user_link moves the values
when a login and an employee are linked or unlinked.
"""
from datetime import date

from sqlalchemy import and_, func, or_

from app.extensions import db
from app.models.employee import Employee
from app.models.role import Role
from app.models.user import User
from app.utils.date_utils import parse_date

GENDERS = ("Male", "Female", "Other")   # same list as HR > Employee
OLDEST = 1900


class PersonalError(ValueError):
    """A value that cannot be saved; the message is shown to the user as is (400)."""


def as_json(record):
    """record: the User or the Employee that holds the values."""
    dob = record.date_of_birth if record else None
    return {"dateOfBirth": dob.isoformat() if dob else None, "gender": (record.gender or None) if record else None}


def holder(user):
    """The record that keeps this login's date of birth and gender."""
    from app.modules.hr.timeoff.common import employee_of_user
    return employee_of_user(user.id) or user


def clean(data):
    """{"dateOfBirth", "gender"} → checked column values. Only the keys that were sent; blank = None."""
    out = {}
    if "dateOfBirth" in data:
        try:
            dob = parse_date((data.get("dateOfBirth") or "").strip() or None, "Date of birth")
        except (ValueError, AttributeError):
            raise PersonalError("Date of birth is not a valid date")
        if dob and dob > date.today():
            raise PersonalError("Date of birth cannot be in the future")
        if dob and dob.year < OLDEST:
            raise PersonalError(f"Date of birth must be after {OLDEST}")
        out["date_of_birth"] = dob
    if "gender" in data:
        gender = str(data.get("gender") or "").strip().capitalize() or None
        if gender and gender not in GENDERS:
            raise PersonalError(f"Gender must be one of: {', '.join(GENDERS)}")
        out["gender"] = gender
    return out


def save(user, values, keep_blank=False):
    """Write clean() values for this login; the caller commits. keep_blank: an empty value leaves
    what is stored (used while linking an employee, so an empty form field never wipes HR's data)."""
    record = holder(user)
    for field, value in values.items():
        if value is not None or not keep_blank:
            setattr(record, field, value)
    return record


def own_row(user_id):
    """The logged-in user with role, date of birth and gender, in one query (GET /auth/me)."""
    by_code = and_(Employee.user_id.is_(None), User.employee_opt_out.is_(False),
                   func.lower(Employee.emp_code) == func.lower(func.trim(User.emp_code)))
    row = (db.session.query(User.id, User.username, User.profile_picture, Role.name.label("role"),
                            User.date_of_birth, User.gender, Employee.id.label("emp_id"),
                            Employee.date_of_birth.label("emp_dob"), Employee.gender.label("emp_gender"))
           .outerjoin(Role, Role.id == User.global_role_id)
           .outerjoin(Employee, or_(Employee.user_id == User.id, by_code))
           .filter(User.id == user_id)
           .order_by(Employee.user_id.is_(None))      # a real link wins over a matching code
           .first())
    if not row:
        return None
    dob, gender = (row.emp_dob, row.emp_gender) if row.emp_id else (row.date_of_birth, row.gender)
    return {"id": row.id, "username": row.username, "role": row.role, "profilePicture": row.profile_picture,
            "dateOfBirth": dob.isoformat() if dob else None, "gender": gender or None}

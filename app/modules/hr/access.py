"""Who is HR.

One person, two logins, which the super admin makes in Settings > User ID & Password:
  * User  login ID + password: the normal ERP. In HRMS: own records, plus the limited work a page
          right gives (SHARED).
  * HR    HR mail ID + its own password (users.hr_login_email, hr_password_hash): the whole HRMS, for
          every project. Pages with salary figures (PAY) also need the Payroll tick.
Both belong to the same user row, so HR still cannot decide on their own salary, leave or attendance.

An HR login's token carries hr = true and hrp = the Payroll tick. app/utils/login_token.py compares
both with the user on every request, so taking the tick away ends that login at once.

Outside an HR login the rights from Settings > Role & Designation never make anybody HR:
  HR_ONLY pages  nothing beyond the person's own records (and a manager's own approvals)
  SHARED pages   recruitment: see vacancies and candidates without salary, raise a vacancy as a draft
                 onboarding: tick off tasks that are not HR's
                 employee master: the directory, no personal or salary details
                 performance: reviews and discipline cases of the people reporting to them
                 circular / notice: write drafts, HR publishes
"""
import re

from flask_jwt_extended import get_jwt

from app.extensions import db
from app.response import res

PAY = {"payroll", "statutory_compliance", "offer_letter", "appointment_letter", "employee_fnf"}
HR_ONLY = PAY | {"hr_attendance", "leave", "fy_kra"}
SHARED = {"recruitment", "onboarding", "employee_management", "employee_master", "performance_appraisal",
          "circular", "notice"}
# opened from an HR login too, but their rights do not make anybody HR
ALSO = {"org_structure", "hr_gang_tracker", "it_office_asset", "travel_expense"}
PAY_FIELDS = ("ctc_annual", "basic_monthly", "hra_monthly", "special_allowance", "other_allowances", "pf_applicable",
              "pf_uan", "esi_applicable", "gratuity_eligible", "bank_name", "bank_account_masked", "ifsc_code",
              "payment_mode")

MIN_PASSWORD = 8
_MAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
OWN = "You cannot do this on your own record. Another HR person must do it."


def claims():
    """Claims of this request's checked token, or {}."""
    try:
        return get_jwt() or {}
    except RuntimeError:
        return {}


def in_hr():
    return claims().get("hr") is True


def has_payroll():
    return in_hr() and claims().get("hrp") is True


def holds(page, action):
    """The one check behind every page right: the right itself, and an HR login where the page needs one."""
    if not (claims().get("permissions") or {}).get(f"{page}.{action}"):
        return False
    if page in PAY:
        return has_payroll()
    return in_hr() if page in HR_ONLY else True


def login_claims(user):
    """Extra claims of an HR login."""
    pages = HR_ONLY | SHARED | ALSO
    if not user.hr_payroll:
        pages = pages - PAY
    perms = {f"{p}.{a}": True for p in sorted(pages) for a in ("VIEW", "EDIT")}
    if user.hr_payroll and _is_fnf_approver(user.id):
        perms["employee_fnf.APPROVER"] = True
    return {"hr": True, "hrp": bool(user.hr_payroll), "permissions": perms}


def _is_fnf_approver(user_id):
    from app.models.approval_path import ApprovalPath
    return ApprovalPath.query.filter_by(user_id=user_id, module_code="employee_fnf", path_type="APPROVER").first() is not None


def over(payload, hr_access, hr_payroll):
    """True when an HR login must stop: the user is no longer HR, or the Payroll tick changed."""
    return bool(payload.get("hr")) and (not hr_access or bool(payload.get("hrp")) != bool(hr_payroll))


def user_by_mail(text):
    """The user whose HR mail ID this is, while they are HR."""
    from app.models.user import User
    mail = str(text or "").strip().lower()
    return User.query.filter_by(hr_login_email=mail, hr_access=True).first() if "@" in mail else None


def is_own(employee_id):
    """Is this the logged-in person's own employee record? HR may not decide on itself."""
    from app.modules.hr.timeoff.common import employee_of_user, uid
    me = employee_of_user(uid())
    try:
        return bool(me and employee_id and me.id == int(employee_id))
    except (TypeError, ValueError):
        return False


def own_refused(employee_id):
    """The refusal when an HR person works on their own record, else None."""
    return res(OWN, [], 403) if is_own(employee_id) else None


def hr_users(payroll=False):
    from app.models.user import User
    q = db.session.query(User.id).filter(User.hr_access.is_(True), User.is_active.isnot(False))
    if payroll:
        q = q.filter(User.hr_payroll.is_(True))
    return sorted(u for (u,) in q)


# ─── Settings > User ID & Password > HR Access (super admin) ─────

def list_access():
    from app.models.hr_time import HrAccessLog
    from app.models.user import User
    from app.modules.hr.timeoff.common import edit_holders
    pages = {}
    for p in sorted(HR_ONLY | SHARED):
        for u in edit_holders(p):
            pages.setdefault(u, []).append(p)
    users = User.query.filter(User.is_active.isnot(False)).order_by(User.username).all()
    names = {u.id: u.username for u in users}
    last = {}
    for row in HrAccessLog.query.order_by(HrAccessLog.id):
        last[row.user_id] = row
    out = []
    for u in users:
        if not _may_be_hr(u):
            continue
        row = last.get(u.id)
        out.append({
            "id": u.id, "username": u.username, "login_username": u.login_username, "emp_code": u.emp_code,
            **login_json(u), "edit_pages": pages.get(u.id, []),
            "changed_by": names.get(row.changed_by) if row else None,
            "changed_at": row.changed_at.isoformat() if row and row.changed_at else None,
        })
    return res("ok", out)


def _may_be_hr(user):
    return (user.global_role.name if user.global_role else None) not in ("master", "guest")


class AccessError(Exception):
    pass


def login_json(user):
    """HR login of a user, for the super admin's screens. ready = a mail ID and password exist."""
    return {"hr": bool(user.hr_access), "payroll": bool(user.hr_payroll), "hr_email": user.hr_login_email,
            "ready": bool(user.hr_access and user.hr_login_email and user.hr_password_hash)}


def _on(v):
    return v is True or str(v).lower() == "true"


def apply_access(user, data, by):
    """Give, change or take away the HR login. data = {hr, payroll, email, password}; an empty password
    keeps the present one. Does not commit. Raises AccessError."""
    from app.models.hr_time import HrAccessLog
    from app.models.user import User
    if not _may_be_hr(user):
        if _on(data.get("hr")):
            raise AccessError("A guest or master login cannot be HR")
        data = {}
    before = (bool(user.hr_access), bool(user.hr_payroll), user.hr_login_email, user.hr_password_hash)
    if _on(data.get("hr")):
        mail = str(data.get("email") or user.hr_login_email or "").strip().lower()
        password = str(data.get("password") or "")
        if user.is_active is False:
            raise AccessError("This login is deactivated")
        if not mail:
            raise AccessError("Enter the HR mail ID")
        if len(mail) > 120 or not _MAIL.match(mail):
            raise AccessError("The HR mail ID is not a valid e-mail address")
        with db.session.no_autoflush:
            taken = User.query.filter(User.hr_login_email == mail, User.id != user.id).first()
        if taken:
            raise AccessError(f"{mail} is already the HR mail ID of {taken.username}")
        if not password and not user.hr_password_hash:
            raise AccessError("Enter a password for the HR login")
        if password and len(password) < MIN_PASSWORD:
            raise AccessError(f"The HR password needs at least {MIN_PASSWORD} characters")
        user.hr_access, user.hr_payroll, user.hr_login_email = True, _on(data.get("payroll")), mail
        if password:
            user.set_hr_password(password)
    else:
        user.hr_access = user.hr_payroll = False
        user.hr_login_email = user.hr_password_hash = None
    if before != (user.hr_access, user.hr_payroll, user.hr_login_email, user.hr_password_hash):
        db.session.add(HrAccessLog(user_id=user.id, hr_access=user.hr_access, hr_payroll=user.hr_payroll, changed_by=int(by)))


def save_access(user_id, data, by):
    from app.models.user import User
    user = User.query.filter_by(id=user_id).with_for_update().first()
    if not user or not _may_be_hr(user):
        return res("User not found", [], 404)
    try:
        apply_access(user, data, by)
    except AccessError as err:
        db.session.rollback()
        return res(str(err), [], 400)
    db.session.commit()
    return res("HR login saved", {"id": user.id, **login_json(user)})

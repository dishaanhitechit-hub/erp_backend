"""Shared bits for Attendance, Leave and Statutory: who is asking, settings, day types,
notifications."""
import copy
import json
import logging
import math
import os
from datetime import date, datetime, timedelta

from flask_jwt_extended import get_jwt_identity
from sqlalchemy import func

from app.extensions import db
from app.models.employee import Employee
from app.models.hr_time import DEFAULT_SETTINGS, HrHoliday, HrSetting
from app.models.user import User
from app.modules.hr import access

log = logging.getLogger(__name__)


# ─── who is asking ───────────────────────────────────────────────

def uid():
    try:
        v = get_jwt_identity()
        return int(v) if v else None
    except Exception:
        return None


perm = access.holds


def is_hr(page):
    """An HR login that can edit the page: sees and changes everybody's records."""
    return access.in_hr() and perm(page, "EDIT")


def employee_of_user(user_id):
    """The employee record of a login: linked by employees.user_id, else same emp code."""
    if not user_id:
        return None
    e = Employee.query.filter_by(user_id=user_id).first()
    if e:
        return e
    u = User.query.get(user_id)
    if not u or u.employee_opt_out:
        return None
    code = (u.emp_code or "").strip()
    if not code:
        return None
    return (Employee.query.filter(func.lower(Employee.emp_code) == code.lower())
            .filter(Employee.user_id.is_(None)).first())


def user_of_employee(emp):
    """The login of an employee (for notifications), or None."""
    if not emp:
        return None
    if emp.user_id:
        return User.query.get(emp.user_id)
    if emp.emp_code:
        linked = db.session.query(Employee.user_id).filter(Employee.user_id.isnot(None))
        return (User.query.filter(func.lower(User.emp_code) == emp.emp_code.lower())
                .filter(User.employee_opt_out.is_(False)).filter(~User.id.in_(linked)).first())
    return None


def emp_brief(e):
    if not e:
        return None
    return {
        "id": e.id, "emp_code": e.emp_code, "full_name": e.full_name, "designation": e.designation,
        "department": e.department, "date_of_joining": str(e.date_of_joining) if e.date_of_joining else None,
        "employee_status": e.employee_status, "reporting_manager_id": e.reporting_manager_id,
        "user_id": e.user_id,
    }


def page_editors(page):
    """The HR people to tell about something on this page. Until the super admin has marked
    anybody as HR: those who hold EDIT on it."""
    return access.hr_users(payroll=page in access.PAY) or edit_holders(page)


def edit_holders(page):
    """Active users holding <page>.EDIT in any project: through their designation or
    given to them alone (the same two sources as get_user_permissions)."""
    from app.models.feature_page import FeaturePage
    from app.models.permission_action import PermissionAction
    from app.models.project_designation_permission import ProjectDesignationPermission as DesigPerm
    from app.models.project_role import ProjectUserRole
    from app.models.project_user_permission import ProjectUserPermission as UserPerm
    from app.models.user import User

    roles = (db.session.query(ProjectUserRole.user_id)
             .join(User, User.id == ProjectUserRole.user_id).filter(User.is_active.isnot(False)))
    by_designation = roles.join(
        DesigPerm, (DesigPerm.project_id == ProjectUserRole.project_id)
        & (DesigPerm.designation_id == ProjectUserRole.designation_id)
        & (DesigPerm.team_id == ProjectUserRole.team_id))
    by_user = roles.join(UserPerm, UserPerm.project_user_role_id == ProjectUserRole.id)
    out = set()
    for q, perm in ((by_designation, DesigPerm), (by_user, UserPerm)):
        out |= {u for (u,) in (
            q.join(FeaturePage, FeaturePage.id == perm.page_id)
            .join(PermissionAction, PermissionAction.id == perm.action_id)
            .filter(FeaturePage.page_code == page, PermissionAction.action_name == "EDIT",
                    perm.allowed.is_(True)))}
    return sorted(out)


# ─── settings ────────────────────────────────────────────────────

def _merge(base, over):
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def get_settings():
    row = HrSetting.query.get("time_settings")
    saved = {}
    if row and row.value:
        try:
            saved = json.loads(row.value)
        except ValueError:
            saved = {}
    return _merge(DEFAULT_SETTINGS, saved)


def save_settings(data):
    merged = _merge(get_settings(), data or {})
    row = HrSetting.query.get("time_settings") or HrSetting(key="time_settings")
    row.value = json.dumps(merged)
    row.updated_by = uid()
    db.session.add(row)
    return merged


# ─── dates ───────────────────────────────────────────────────────

def to_date(v):
    if isinstance(v, date) and not isinstance(v, datetime):
        return v
    if isinstance(v, datetime):
        return v.date()
    try:
        return datetime.strptime(str(v)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def holidays_between(start, end):
    return {h.holiday_date: h for h in HrHoliday.query.filter(HrHoliday.holiday_date.between(start, end)).all()}


def day_type(d, settings=None, holidays=None):
    """Working / Sunday (any weekly off) / National / Holiday."""
    s = settings or get_settings()
    hol = holidays if holidays is not None else holidays_between(d, d)
    h = hol.get(d)
    if h:
        return "National" if h.holiday_type == "National" else "Holiday"
    if d.weekday() in (s.get("week_off_days") or [6]):
        return "Sunday"
    return "Working"


def tracking_from(settings=None):
    """First date an unmarked working day counts as Absent."""
    s = settings or get_settings()
    d = to_date((s.get("attendance") or {}).get("tracking_from"))
    if d:
        return d
    from app.models.hr_time import HrAttendance
    first = db.session.query(func.min(HrAttendance.att_date)).scalar()
    return first or date.today()


def leave_days(from_d, to_d, half_day=None, settings=None):
    """Working days in a leave: weekly offs and holidays are not counted."""
    if not from_d or not to_d or to_d < from_d:
        return 0
    if half_day and from_d == to_d:
        return 0.5 if day_type(from_d, settings) == "Working" else 0
    s = settings or get_settings()
    hol = holidays_between(from_d, to_d)
    n, d = 0, from_d
    while d <= to_d:
        if day_type(d, s, hol) == "Working":
            n += 1
        d += timedelta(days=1)
    return n


def fy(d):
    y = d.year if d.month >= 4 else d.year - 1
    return f"{y}-{str(y + 1)[-2:]}"


def next_no(model, column, prefix_code, d=None):
    d = d or date.today()
    prefix = f"{prefix_code}/{fy(d)}/"
    last = db.session.query(column).filter(column.like(f"{prefix}%")).order_by(column.desc()).first()
    seq = int(last[0].rsplit("/", 1)[-1]) + 1 if last else 1
    return f"{prefix}{seq:04d}"


def distance_m(lat1, lng1, lat2, lng2):
    """Great-circle distance in metres."""
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return int(round(2 * r * math.asin(math.sqrt(a))))


# ─── notifications: ERP bell + phone push + email ─────────────────

def notify(user_ids, *, title, body, link_path, kind="hr_leave", email_subject=None, email_rows=None):
    """Never raises. email_rows = [(label, value), …] for a small table in the email."""
    ids = sorted({int(u) for u in (user_ids or []) if u})
    if not ids:
        return
    try:
        from app.modules.communication.chatting.notification_service import push_notification
        for u in ids:
            push_notification(u, kind, title, body, {"link": link_path})
    except Exception:
        log.warning("HR notify (bell) failed", exc_info=True)

    if not get_settings().get("email_notify", True):
        return
    try:
        emails = [u.email for u in User.query.filter(User.id.in_(ids)).all() if u.email]
        if not emails:
            return
        link = f"{(os.getenv('FRONTEND_BASE_URL') or '').rstrip('/')}{link_path}"
        rows = "".join(
            f"<tr><td style='padding:4px 10px;border:1px solid #b5b5b5;background:#d6e6f2'>{k}</td>"
            f"<td style='padding:4px 10px;border:1px solid #b5b5b5'>{v if v not in (None, '') else '-'}</td></tr>"
            for k, v in (email_rows or [])
        )
        html = (
            f"<div style='font-family:Arial,sans-serif;font-size:13px'>"
            f"<p><b>{title}</b></p><p>{body}</p>"
            f"<table style='border-collapse:collapse'>{rows}</table>"
            f"<p><a href='{link}'>Open in ERP</a></p></div>"
        )
        from app.utils.background import run_in_background
        from app.utils.email_service import send_email
        run_in_background(send_email, emails, email_subject or title, html)
    except Exception:
        log.warning("HR notify (email) failed", exc_info=True)

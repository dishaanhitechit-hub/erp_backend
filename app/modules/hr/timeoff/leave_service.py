"""Leave: types, holidays, balances (ledger), requests with approval, settings."""
import json
from datetime import date, datetime, timedelta

from sqlalchemy import func

from app.extensions import db
from app.utils.pagination import paginate_query
from app.models.employee import Employee
from app.models.hr_time import (
    DEFAULT_LEAVE_TYPES, HOLIDAY_TYPES, HrAttendance, HrHoliday, HrLeaveLedger, HrLeaveRequest, HrLeaveType,
)
from app.models.user import User
from app.modules.hr.access import OWN, is_own
from app.response import res

from . import timing
from .common import (
    emp_brief, employee_of_user, get_settings, holidays_between, is_hr, leave_days, next_no, notify, perm,
    save_settings, to_date, uid, user_of_employee,
)

PAGE = "leave"
LINK = "/hr-management/admin/leave"


def _num(v, default=None):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _deny():
    return res("Only HR (Leave edit permission) can do this", [], 403)


# ─── types ───────────────────────────────────────────────────────

def ensure_types():
    if HrLeaveType.query.count():
        return
    for i, (code, name, quota, cf) in enumerate(DEFAULT_LEAVE_TYPES):
        db.session.add(HrLeaveType(code=code, name=name, annual_quota=quota, carry_forward=cf,
                                   allow_negative=(code == "LOP"), is_paid=(code != "LOP"), sort_order=i))
    db.session.commit()


def active_types():
    ensure_types()
    return HrLeaveType.query.filter_by(is_active=True).order_by(HrLeaveType.sort_order, HrLeaveType.id).all()


def comp_off_type_id(rule):
    """Leave type a comp-off rule credits; default the CO type."""
    if rule and rule.get("leave_type_id"):
        return int(rule["leave_type_id"])
    co = HrLeaveType.query.filter_by(code="CO").first()
    return co.id if co else None


def list_types():
    ensure_types()
    rows = HrLeaveType.query.order_by(HrLeaveType.sort_order, HrLeaveType.id).all()
    return res("ok", [t.to_dict() for t in rows])


def save_type(data, type_id=None):
    if not is_hr(PAGE):
        return _deny()
    code = (data.get("code") or "").strip().upper()
    name = (data.get("name") or "").strip()
    if not code or not name:
        return res("Code and name are required", [], 400)
    clash = HrLeaveType.query.filter(func.upper(HrLeaveType.code) == code)
    if type_id:
        clash = clash.filter(HrLeaveType.id != type_id)
    if clash.first():
        return res(f"Leave code {code} already exists", [], 409)
    t = HrLeaveType.query.get(type_id) if type_id else HrLeaveType()
    if type_id and not t:
        return res("Leave type not found", [], 404)
    t.code, t.name = code, name
    quota = _num(data.get("annual_quota"), 0)
    if quota < 0:
        return res("Yearly quota cannot be negative", [], 400)
    t.annual_quota = quota
    for k in ("carry_forward", "allow_half_day", "allow_negative", "is_paid", "is_active"):
        if k in data:
            setattr(t, k, bool(data[k]))
    if "sort_order" in data:
        t.sort_order = int(data.get("sort_order") or 0)
    db.session.add(t)
    db.session.commit()
    return res("Leave type saved", t.to_dict())


# ─── holidays ────────────────────────────────────────────────────

def list_holidays(args):
    year = int(args.get("year") or date.today().year)
    rows = (HrHoliday.query.filter(HrHoliday.holiday_date.between(date(year, 1, 1), date(year, 12, 31)))
            .order_by(HrHoliday.holiday_date).all())
    return res("ok", [h.to_dict() for h in rows])


def save_holiday(data, hid=None):
    if not is_hr(PAGE):
        return _deny()
    d = to_date(data.get("holiday_date"))
    name = (data.get("name") or "").strip()
    htype = data.get("holiday_type") or "Festival"
    if not d or not name:
        return res("Date and name are required", [], 400)
    if htype not in HOLIDAY_TYPES:
        return res(f"Holiday type must be one of {', '.join(HOLIDAY_TYPES)}", [], 400)
    clash = HrHoliday.query.filter(HrHoliday.holiday_date == d)
    if hid:
        clash = clash.filter(HrHoliday.id != hid)
    other = clash.first()
    if other:
        return res(f"{d.strftime('%d %b %Y')} is already a holiday ({other.name})", [], 409)
    h = HrHoliday.query.get(hid) if hid else HrHoliday(created_by=uid())
    if hid and not h:
        return res("Holiday not found", [], 404)
    h.holiday_date, h.name, h.holiday_type = d, name, htype
    db.session.add(h)
    db.session.commit()
    return res("Holiday saved", h.to_dict())


def delete_holiday(hid):
    if not is_hr(PAGE):
        return _deny()
    h = HrHoliday.query.get(hid)
    if not h:
        return res("Holiday not found", [], 404)
    db.session.delete(h)
    db.session.commit()
    return res("Holiday removed", {"id": hid})


# ─── balances ────────────────────────────────────────────────────

def ensure_quotas(emps, year):
    """Credit each yearly quota once per employee per year (part year for joiners)."""
    done = set(db.session.query(HrLeaveLedger.employee_id, HrLeaveLedger.leave_type_id)
               .filter(HrLeaveLedger.employee_id.in_([e.id for e in emps]), HrLeaveLedger.year == year,
                       HrLeaveLedger.entry_type == "Quota").all())
    quotas = [(t.id, float(t.annual_quota or 0)) for t in active_types()]
    added = False
    for emp in emps:
        doj = emp.date_of_joining
        if doj and doj.year > year:
            continue
        months = 12 - doj.month + 1 if doj and doj.year == year else 12
        for type_id, q in quotas:
            if q <= 0 or (emp.id, type_id) in done:
                continue
            days = round(q * months / 12 * 2) / 2      # nearest half day
            if days <= 0:
                continue
            db.session.add(HrLeaveLedger(employee_id=emp.id, leave_type_id=type_id, year=year, entry_type="Quota",
                                         days=days, entry_date=date(year, 1, 1) if months == 12 else doj,
                                         remarks=f"Yearly quota {year}" + ("" if months == 12 else f" ({months} months)")))
            added = True
    if added:
        db.session.commit()


def balances(emp, year):
    ensure_quotas([emp], year)
    return _balances_of([emp.id], year, active_types())[emp.id]


def _balances_of(emp_ids, year, types):
    """{employee id: [balance of each leave type]}. Quotas must be credited first (ensure_quotas)."""
    carry = {t.id for t in types if t.carry_forward}
    sums = {}                       # (employee, leave type) -> {entry type: days}
    L = HrLeaveLedger
    for emp_id, type_id, yr, entry, days in (
            db.session.query(L.employee_id, L.leave_type_id, L.year, L.entry_type, func.sum(L.days))
            .filter(L.employee_id.in_(emp_ids), L.year <= year)
            .group_by(L.employee_id, L.leave_type_id, L.year, L.entry_type)):
        if yr == year or type_id in carry:
            mine = sums.setdefault((emp_id, type_id), {})
            mine[entry] = mine.get(entry, 0) + (days or 0)
    R = HrLeaveRequest
    waiting = {(e, t): float(days or 0) for e, t, days in
               db.session.query(R.employee_id, R.leave_type_id, func.sum(R.days))
               .filter(R.employee_id.in_(emp_ids), R.status == "Pending")
               .group_by(R.employee_id, R.leave_type_id)}
    base = [(t.id, t.to_dict()) for t in types]
    return {e: [_balance_row(d, {k: float(v) for k, v in sums.get((e, tid), {}).items()}, waiting.get((e, tid), 0.0))
                for tid, d in base] for e in emp_ids}


def _balance_row(leave_type, sums, pending):
    credited = sum(v for k, v in sums.items() if k in ("Opening", "Quota", "Comp-off", "Adjustment"))
    balance = round(sum(sums.values()), 2)
    return {
        **leave_type,
        "credited": round(credited, 2),
        "comp_off": round(sums.get("Comp-off", 0), 2),
        "taken": round(-sums.get("Taken", 0) - sums.get("Reversal", 0), 2),
        "balance": balance,
        "pending": round(pending, 2),
        "available": round(balance - pending, 2),
    }


def all_balances(args):
    if not (is_hr(PAGE) or perm(PAGE, "VIEW")):
        return _deny()
    year = int(args.get("year") or date.today().year)
    q = Employee.query.filter(Employee.employee_status != "Inactive")
    if args.get("department"):
        q = q.filter(Employee.department == args["department"])
    q = q.order_by(Employee.full_name)
    ensure_quotas(q.all(), year)
    emps = q.all()                  # again: crediting quotas commits, which drops what was loaded
    types = active_types()
    found = _balances_of([e.id for e in emps], year, types)
    rows = [{**emp_brief(e), "balances": {str(b["id"]): {"balance": b["balance"], "pending": b["pending"],
                                                         "taken": b["taken"]} for b in found[e.id]}} for e in emps]
    return res("ok", {"types": [t.to_dict() for t in types], "rows": rows, "year": year})


def ledger(args):
    emp_id = int(args.get("employee_id") or 0)
    me = employee_of_user(uid())
    if not (is_hr(PAGE) or perm(PAGE, "VIEW") or (me and me.id == emp_id)):
        return _deny()
    year = int(args.get("year") or date.today().year)
    q = HrLeaveLedger.query.filter_by(employee_id=emp_id).filter(HrLeaveLedger.year == year)
    if args.get("leave_type_id"):
        q = q.filter_by(leave_type_id=int(args["leave_type_id"]))
    return res("ok", [r.to_dict() for r in q.order_by(HrLeaveLedger.entry_date, HrLeaveLedger.id).all()])


def adjust(data):
    """HR opening balance / correction. Remarks are required."""
    if not is_hr(PAGE):
        return _deny()
    emp = Employee.query.get(int(data.get("employee_id") or 0))
    t = HrLeaveType.query.get(int(data.get("leave_type_id") or 0))
    days = _num(data.get("days"))
    entry_type = data.get("entry_type") or "Adjustment"
    remarks = (data.get("remarks") or "").strip()
    if not emp or not t:
        return res("Pick the employee and the leave type", [], 400)
    if is_own(emp.id):
        return res(OWN, [], 403)
    if not days:
        return res("Enter the days to add (or a minus figure to take away)", [], 400)
    if entry_type not in ("Opening", "Adjustment"):
        return res("Entry type must be Opening or Adjustment", [], 400)
    if not remarks:
        return res("Remarks are required for a balance change", [], 400)
    year = int(data.get("year") or date.today().year)
    db.session.add(HrLeaveLedger(employee_id=emp.id, leave_type_id=t.id, year=year, entry_type=entry_type,
                                 days=days, entry_date=date.today(), remarks=remarks, created_by=uid()))
    db.session.commit()
    return res("Balance updated", {b["id"]: b for b in balances(emp, year)}.get(t.id))


# ─── requests ────────────────────────────────────────────────────

def _approvers_for(emp, settings):
    ids = []
    if emp.reporting_manager_id:
        ids.append(int(emp.reporting_manager_id))
    ids += [int(x) for x in (settings.get("approver_user_ids") or []) if x]
    own = user_of_employee(emp)
    return [i for i in dict.fromkeys(ids) if not own or i != own.id]


def _user_names(ids):
    if not ids:
        return []
    return [u.username for u in User.query.filter(User.id.in_(ids)).all()]


def preview(args):
    f, t = to_date(args.get("from_date")), to_date(args.get("to_date") or args.get("from_date"))
    half = args.get("half_day") or None
    if not f or not t:
        return res("ok", {"days": 0, "skipped": []})
    if t < f:
        return res("To date is before From date", [], 400)
    s = get_settings()
    hol = holidays_between(f, t)
    skipped, d = [], f
    while d <= t:
        h = hol.get(d)
        if h:
            skipped.append({"date": str(d), "why": h.name})
        elif d.weekday() in (s.get("week_off_days") or [6]):
            skipped.append({"date": str(d), "why": "Weekly off"})
        d += timedelta(days=1)
    return res("ok", {"days": leave_days(f, t, half, s), "skipped": skipped})


def apply_leave(data):
    me = employee_of_user(uid())
    hr = is_hr(PAGE)
    emp = Employee.query.get(int(data["employee_id"])) if hr and data.get("employee_id") else me
    if not emp:
        return res("Your login is not linked to an employee record. Ask HR to link it on Attendance › Employee Setup.", [], 400)
    t = HrLeaveType.query.get(int(data.get("leave_type_id") or 0))
    if not t or not t.is_active:
        return res("Pick a leave type", [], 400)
    f = to_date(data.get("from_date"))
    to = to_date(data.get("to_date") or data.get("from_date"))
    if not f or not to:
        return res("From and To dates are required", [], 400)
    if to < f:
        return res("To date is before From date", [], 400)
    half = data.get("half_day") or None
    if half and f != to:
        return res("Half day leave is for one date only", [], 400)
    if half and not t.allow_half_day:
        return res(f"{t.name} cannot be taken for half a day", [], 400)
    reason = (data.get("reason") or "").strip()
    if not reason:
        return res("Reason is required", [], 400)
    s = get_settings()
    days = leave_days(f, to, half, s)
    if days <= 0:
        return res("These dates are all weekly offs / holidays — no leave is needed", [], 400)
    clash = HrLeaveRequest.query.filter(
        HrLeaveRequest.employee_id == emp.id, HrLeaveRequest.status.in_(["Pending", "Approved"]),
        HrLeaveRequest.from_date <= to, HrLeaveRequest.to_date >= f).first()
    if clash:
        return res(f"Overlaps {clash.request_no} ({clash.status}, {clash.from_date:%d %b} – {clash.to_date:%d %b})", [], 409)
    if not t.allow_negative:
        bal = {b["id"]: b for b in balances(emp, f.year)}.get(t.id) or {}
        if days > bal.get("available", 0) + 1e-9:
            return res(f"Not enough {t.name}: {bal.get('available', 0):g} day(s) available, {days:g} asked "
                       f"(balance {bal.get('balance', 0):g}, {bal.get('pending', 0):g} waiting for approval)", [], 400)
    approvers = _approvers_for(emp, s)
    r = HrLeaveRequest(
        request_no=next_no(HrLeaveRequest, HrLeaveRequest.request_no, "LR", f), employee_id=emp.id,
        leave_type_id=t.id, from_date=f, to_date=to, half_day=half, days=days, reason=reason,
        contact_during_leave=(data.get("contact_during_leave") or "").strip() or None,
        status="Pending", approver_user_ids=json.dumps(approvers), applied_by=uid(),
    )
    db.session.add(r)
    db.session.commit()
    when = f"{f:%d %b %Y}" + ("" if f == to else f" to {to:%d %b %Y}") + (f" ({half})" if half else "")
    notify(approvers, title=f"Leave request {r.request_no} from {emp.full_name}",
           body=f"{t.name}, {days:g} day(s), {when}. Reason: {reason}",
           link_path=f"{LINK}?tab=approvals", email_subject=f"Leave request {r.request_no} – {emp.full_name}",
           email_rows=[("Employee", f"{emp.full_name} ({emp.emp_code})"), ("Leave", t.name), ("Dates", when),
                       ("Days", f"{days:g}"), ("Reason", reason)])
    msg = "Leave request sent" + (f" to {', '.join(_user_names(approvers))}" if approvers else " — no approver is set, HR will decide")
    return res(msg, r.to_dict())


def _approval_rows():
    """Pending requests this user should decide: asked by name, or HR when nobody was asked."""
    u = uid()
    hr = is_hr(PAGE) or perm(PAGE, "APPROVER")
    return [r for r in HrLeaveRequest.query.filter(HrLeaveRequest.status == "Pending")
            .order_by(HrLeaveRequest.from_date).all()
            if u in r.approvers() or (hr and not r.approvers())]


def _can_decide(r):
    return uid() in r.approvers() or is_hr(PAGE) or perm(PAGE, "APPROVER")


def list_requests(args):
    me = employee_of_user(uid())
    scope = args.get("scope") or "mine"
    q = HrLeaveRequest.query
    if scope == "mine":
        if not me:
            return res("ok", [])
        q = q.filter(HrLeaveRequest.employee_id == me.id)
    elif scope == "approvals":
        return res("ok", [r.to_dict() for r in _approval_rows()])
    else:
        if not (is_hr(PAGE) or perm(PAGE, "VIEW") or perm(PAGE, "APPROVER")):
            return _deny()
    if args.get("status"):
        q = q.filter(HrLeaveRequest.status == args["status"])
    if args.get("employee_id"):
        q = q.filter(HrLeaveRequest.employee_id == int(args["employee_id"]))
    if args.get("from"):
        q = q.filter(HrLeaveRequest.to_date >= to_date(args["from"]))
    if args.get("to"):
        q = q.filter(HrLeaveRequest.from_date <= to_date(args["to"]))
    rows = paginate_query(q.order_by(HrLeaveRequest.id.desc()))[0]
    return res("ok", [r.to_dict() for r in rows])


def decide(req_id, data):
    r = HrLeaveRequest.query.get(req_id)
    if not r:
        return res("Leave request not found", [], 404)
    if not _can_decide(r):
        return res("You are not an approver of this request", [], 403)
    if is_own(r.employee_id):
        return res(OWN, [], 403)
    if r.status != "Pending":
        return res(f"This request is already {r.status}", [], 409)
    action = data.get("action")
    remarks = (data.get("remarks") or "").strip()
    if action not in ("approve", "reject"):
        return res("Action must be approve or reject", [], 400)
    if action == "reject" and not remarks:
        return res("Give a reason for rejecting", [], 400)
    if action == "approve" and not r.leave_type.allow_negative:
        b = {x["id"]: x for x in balances(r.employee, r.from_date.year)}.get(r.leave_type_id) or {}
        if float(r.days) > b.get("balance", 0) + 1e-9:
            return res(f"Balance is only {b.get('balance', 0):g} day(s) now — cannot approve {float(r.days):g}", [], 400)
    r.status = "Approved" if action == "approve" else "Rejected"
    r.decided_by, r.decided_at, r.decision_remarks = uid(), datetime.now(), remarks or None
    if action == "approve":
        db.session.add(HrLeaveLedger(employee_id=r.employee_id, leave_type_id=r.leave_type_id, year=r.from_date.year,
                                     entry_type="Taken", days=-float(r.days), entry_date=r.from_date,
                                     ref_type="request", ref_id=r.id, remarks=r.request_no, created_by=uid()))
        _recheck(r)
    db.session.commit()
    _tell_employee(r, f"Your leave {r.request_no} is {r.status.lower()}",
                   f"{r.leave_type.name}, {float(r.days):g} day(s) from {r.from_date:%d %b %Y}."
                   + (f" Remarks: {remarks}" if remarks else ""))
    return res(f"Leave {r.status.lower()}", r.to_dict())


def cancel(req_id, data):
    r = HrLeaveRequest.query.get(req_id)
    if not r:
        return res("Leave request not found", [], 404)
    me = employee_of_user(uid())
    own = me and me.id == r.employee_id
    hr = is_hr(PAGE)
    remarks = (data.get("remarks") or "").strip()
    if r.status == "Pending":
        if not (own or hr):
            return res("Only the employee or HR can withdraw this request", [], 403)
    elif r.status == "Approved":
        if not hr:
            return res("Approved leave can be cancelled by HR only — ask HR", [], 403)
        if own:
            return res(OWN, [], 403)
        if not remarks:
            return res("Give a reason for cancelling approved leave", [], 400)
        db.session.add(HrLeaveLedger(employee_id=r.employee_id, leave_type_id=r.leave_type_id, year=r.from_date.year,
                                     entry_type="Reversal", days=float(r.days), entry_date=date.today(),
                                     ref_type="request", ref_id=r.id, remarks=f"{r.request_no} cancelled: {remarks}",
                                     created_by=uid()))
    else:
        return res(f"This request is already {r.status}", [], 409)
    was = r.status
    r.status, r.decided_by, r.decided_at = "Cancelled", uid(), datetime.now()
    r.decision_remarks = remarks or ("Withdrawn by employee" if own else "Cancelled by HR")
    if was == "Approved":
        _recheck(r)
    db.session.commit()
    if was == "Pending":
        notify(r.approvers(), title=f"Leave request {r.request_no} withdrawn",
               body=f"{r.employee.full_name} withdrew the request.", link_path=f"{LINK}?tab=approvals")
    if not own:
        _tell_employee(r, f"Your leave {r.request_no} was cancelled", r.decision_remarks)
    return res("Leave cancelled", r.to_dict())


def _recheck(r):
    """Leave decided after the day was marked: late, early and Absent of those days are worked out again."""
    from .attendance_service import recheck
    db.session.flush()
    recheck(r.employee_id, r.from_date, r.to_date)


def _tell_employee(r, title, body):
    u = user_of_employee(r.employee)
    if u:
        notify([u.id], title=title, body=body, link_path=LINK,
               email_rows=[("Request", r.request_no), ("Leave", r.leave_type.name),
                           ("Dates", f"{r.from_date:%d %b %Y} to {r.to_date:%d %b %Y}"), ("Status", r.status)])


# ─── my dashboard ────────────────────────────────────────────────

def my_leave(args):
    me = employee_of_user(uid())
    year = int(args.get("year") or date.today().year)
    today = date.today()
    approvals = _approval_rows()
    s = get_settings()
    hol = (HrHoliday.query.filter(HrHoliday.holiday_date >= today).order_by(HrHoliday.holiday_date).limit(8).all())
    out = {
        "employee": emp_brief(me),
        "year": year,
        "can_manage": is_hr(PAGE),
        "can_view_all": is_hr(PAGE) or perm(PAGE, "VIEW") or perm(PAGE, "APPROVER"),
        "approvals_waiting": len(approvals),
        "upcoming_holidays": [h.to_dict() for h in hol],
        "week_off_days": s.get("week_off_days"),
        "types": [t.to_dict() for t in active_types()],
    }
    if me:
        out["balances"] = balances(me, year)
        out["requests"] = [r.to_dict() for r in HrLeaveRequest.query.filter_by(employee_id=me.id)
                           .order_by(HrLeaveRequest.id.desc()).limit(50).all()]
        out["approvers"] = _user_names(_approvers_for(me, s))
        out["comp_offs"] = [a.to_dict() for a in HrAttendance.query.filter(
            HrAttendance.employee_id == me.id, HrAttendance.comp_off_status.isnot(None))
            .order_by(HrAttendance.att_date.desc()).limit(20).all()]
    return res("ok", out)


# ─── settings ────────────────────────────────────────────────────

def get_time_settings():
    s = get_settings()
    ensure_types()
    for rule in s["comp_off"]["rules"].values():
        rule["leave_type_id"] = comp_off_type_id(rule)
    s["approvers"] = [{"id": u.id, "username": u.username} for u in
                      User.query.filter(User.id.in_(s.get("approver_user_ids") or [0])).all()]
    s["can_manage"] = is_hr(PAGE)
    s["office"] = timing.office()
    return res("ok", s)


def put_time_settings(data):
    if not is_hr(PAGE):
        return _deny()
    clean = {}
    if "week_off_days" in data:
        days = sorted({int(x) for x in data["week_off_days"] if str(x).isdigit() and 0 <= int(x) <= 6})
        clean["week_off_days"] = days
    if "approver_user_ids" in data:
        clean["approver_user_ids"] = [int(x) for x in data["approver_user_ids"] if x]
    if "email_notify" in data:
        clean["email_notify"] = bool(data["email_notify"])
    if "comp_off" in data:
        co = data["comp_off"] or {}
        rules = {}
        for key in ("sunday", "national", "holiday"):
            r = (co.get("rules") or {}).get(key)
            if r is None:
                continue
            full_h, full_c = _num(r.get("full_day_hours"), 0), _num(r.get("full_day_credit"), 0)
            half_h, half_c = _num(r.get("half_day_hours"), 0), _num(r.get("half_day_credit"), 0)
            if min(full_h, full_c, half_h, half_c) < 0:
                return res("Hours and leave credits cannot be negative", [], 400)
            if half_h and full_h and half_h > full_h:
                return res(f"{key.title()}: half-day hours cannot be more than full-day hours", [], 400)
            if half_c and full_c and half_c > full_c:
                return res(f"{key.title()}: half-day credit cannot be more than the full-day credit", [], 400)
            lt = r.get("leave_type_id")
            if lt and not HrLeaveType.query.get(int(lt)):
                return res("Unknown leave type in comp-off rule", [], 400)
            rules[key] = {"enabled": bool(r.get("enabled", True)), "leave_type_id": int(lt) if lt else None,
                          "full_day_hours": full_h, "full_day_credit": full_c,
                          "half_day_hours": half_h, "half_day_credit": half_c}
        clean["comp_off"] = {"auto_approve": bool(co.get("auto_approve")), "rules": rules}
    if "attendance" in data:
        a = {**get_settings()["attendance"], **(data["attendance"] or {})}
        clean["attendance"] = {
            "timing_from": str(to_date(a.get("timing_from"))) if to_date(a.get("timing_from")) else None,
            "grace_minutes": int(_num(a.get("grace_minutes"), 15)),
            "full_day_hours": _num(a.get("full_day_hours"), 8),
            "half_day_hours": _num(a.get("half_day_hours"), 4),
            "allow_outside_if_no_site": bool(a.get("allow_outside_if_no_site")),
            "tracking_from": str(to_date(a.get("tracking_from"))) if to_date(a.get("tracking_from")) else None,
        }
    problem = _save_office(data.get("office"), clean.get("attendance"))
    if problem:
        db.session.rollback()
        return res(problem, [], 400)
    save_settings(clean)
    db.session.commit()
    return get_time_settings()


def _save_office(office, new):
    """Store the office timing (not committed) and check it against the attendance rules. Returns what is wrong."""
    from app.modules.mis.task import workhours as wh
    if office:
        try:
            wh.save_settings({k: office[k] for k in wh.OFFICE_KEYS if k in office}, uid(), commit=False)
        except wh.HoursError as e:
            return e.msg
    old = get_settings()["attendance"]
    att = {**old, **(new or {})}
    if not att["timing_from"]:
        return None
    if att["timing_from"] != old["timing_from"] and to_date(att["timing_from"]) < date.today():
        return "Attendance can follow the office timing from today or a later date. Days already marked are not changed."
    if not 0 <= att["grace_minutes"] <= 120:
        return "Allowed minutes must be 0 to 120"
    full, half = float(att["full_day_hours"]), float(att["half_day_hours"])
    if not 0 < half <= full:
        return "Half day hours must be more than 0 and not more than full day hours"
    most = timing.office_minutes()
    if full * 60 > most:
        return (f"Full day hours cannot be more than the office day: {timing.words(most)} without lunch. "
                f"Otherwise everybody would get a half day.")
    return None


def user_options():
    rows = User.query.filter(User.is_active.is_(True)).order_by(User.username).all()
    return res("ok", [{"id": u.id, "username": u.username, "emp_code": u.emp_code, "email": u.email} for u in rows])

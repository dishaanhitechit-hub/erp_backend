"""Attendance: GPS check-in / check-out inside a site boundary, HR register and corrections,
and comp-off (leave credit) for working on a weekly off or a holiday."""
import calendar
from datetime import date, datetime, time, timedelta

from sqlalchemy.exc import IntegrityError

from app.cloudinary_uploader import delete_file_from_storage, https_url
from app.extensions import db
from app.models.employee import Employee
from app.models.hr_time import (
    DAY_STATUSES, HrAttendance, HrAttendanceSite, HrLeaveLedger, HrLeaveRequest, HrLeaveType, HrSiteMember,
)
from app.models.project import Project
from app.models.project_role import ProjectUserRole
from app.models.user import User
from app.modules.hr.access import OWN, is_own
from app.response import res
from app.utils.background import run_in_background

from . import device_service as dev
from . import geo, timing
from .common import (
    day_type, distance_m, emp_brief, employee_of_user, get_settings, holidays_between, is_hr, notify, perm,
    to_date, tracking_from, uid, user_of_employee,
)
from .leave_service import _approvers_for, comp_off_type_id

PAGE = "hr_attendance"
LINK = "/hr-management/admin/attendance"
WORKED = ("Present", "Half Day")
RULE_KEY = {"Sunday": "sunday", "National": "national", "Holiday": "holiday"}


def _deny():
    return res("Only HR (Attendance edit permission) can do this", [], 403)


def _can_view_all():
    return is_hr(PAGE) or perm(PAGE, "VIEW") or perm(PAGE, "APPROVER")


def _month(args):
    m = (args.get("month") or date.today().strftime("%Y-%m"))
    try:
        y, mm = [int(x) for x in m.split("-")[:2]]
        return date(y, mm, 1), date(y, mm, calendar.monthrange(y, mm)[1])
    except (ValueError, TypeError):
        t = date.today()
        return date(t.year, t.month, 1), date(t.year, t.month, calendar.monthrange(t.year, t.month)[1])


def _active_sites():
    return (HrAttendanceSite.query.filter(HrAttendanceSite.is_active.is_(True), HrAttendanceSite.deleted_at.is_(None))
            .order_by(HrAttendanceSite.name).all())


def sites_for(emp):
    """The sites this employee must mark at: those of their login's projects, those HR gave to them,
    and the common ones. Empty when they have no project site and none from HR: they may then mark
    from anywhere, and a place outside every site is left for HR to settle."""
    if not emp:
        return []
    user = user_of_employee(emp)
    projects = {p for (p,) in db.session.query(ProjectUserRole.project_id).filter_by(user_id=user.id)} if user else set()
    given = {m.site_id for m in HrSiteMember.query.filter_by(employee_id=emp.id).all()}
    sites = _active_sites()
    own = {x.id for x in sites if x.id in given or (x.project_id and x.project_id in projects)}
    return [x for x in sites if x.id in own or not x.project_id] if own else []


def _open_warnings():
    return HrAttendance.query.filter_by(site_warning="Open").count()


def _settle(a, reason):
    """Close the warning. A reason given earlier for the same day (check-in, then check-out) is kept."""
    a.site_warning_reason = f"{a.site_warning_reason}; {reason}" if a.site_warning_reason else reason
    a.site_warning, a.site_warning_by, a.site_warning_at = "Settled", uid(), datetime.now()


def _save_place(att_id, column, lat, lng):
    """In the background: the address of a point outside every site."""
    name = geo.address_of(lat, lng)
    if name:
        HrAttendance.query.filter_by(id=att_id).update({column: name})
        db.session.commit()


def _hours(a):
    if a.check_in_at and a.check_out_at and a.check_out_at > a.check_in_at:
        return round((a.check_out_at - a.check_in_at).total_seconds() / 3600 - (a.lunch_minutes or 0) / 60, 2)
    return None


def _apply_hours(a, settings):
    """Set work hours, status and (on an off day / holiday) the comp-off claim."""
    on_time, leave = timing.mark(a, settings)
    a.work_hours = _hours(a)
    att = settings["attendance"]
    # the hours decide the status only for a day the employee marked; what HR chose stays
    if a.work_hours is not None and a.source != "HR" and a.status in (None, "Present", "Half Day"):
        # in and out on time (within the allowed minutes) is a full day, even when it is a few minutes short
        a.status = "Present" if on_time or a.work_hours >= float(att["full_day_hours"]) else "Half Day"
        # too short for half a day; not when the rest of the day is on leave
        if (a.lunch_minutes is not None and a.day_type == "Working" and not leave
                and a.work_hours < float(att["half_day_hours"])):
            a.status = "Absent"
    if a.day_type == "Working" or a.work_hours is None or a.comp_off_status in ("Approved", "Rejected"):
        return None
    rule = settings["comp_off"]["rules"].get(RULE_KEY.get(a.day_type, ""), {})
    if not rule.get("enabled"):
        return None
    credit = 0
    if rule.get("full_day_hours") and a.work_hours >= float(rule["full_day_hours"]):
        credit = float(rule.get("full_day_credit") or 0)
    elif rule.get("half_day_hours") and a.work_hours >= float(rule["half_day_hours"]):
        credit = float(rule.get("half_day_credit") or 0)
    if credit <= 0:
        a.comp_off_status, a.comp_off_days = None, None
        return None
    a.comp_off_days = credit
    a.comp_off_leave_type_id = comp_off_type_id(rule)
    a.comp_off_status = "Pending"
    if settings["comp_off"].get("auto_approve"):
        _credit(a, "Auto approved")
    return credit


def recheck(employee_id, start, end):
    """Work out again the days that follow the office timing and were marked by the employee (not HR's entries)."""
    s = get_settings()
    for a in HrAttendance.query.filter(HrAttendance.employee_id == employee_id, HrAttendance.att_date.between(start, end),
                                       HrAttendance.late_minutes.isnot(None), HrAttendance.source != "HR"):
        a.status = "Present"
        _apply_hours(a, s)


def _credit(a, remarks):
    a.comp_off_status = "Approved"
    a.comp_off_decided_by, a.comp_off_decided_at = uid(), datetime.now()
    a.comp_off_remarks = remarks
    db.session.add(HrLeaveLedger(
        employee_id=a.employee_id, leave_type_id=a.comp_off_leave_type_id, year=a.att_date.year,
        entry_type="Comp-off", days=float(a.comp_off_days), entry_date=a.att_date, ref_type="attendance",
        ref_id=a.id, remarks=f"Worked on {a.att_date:%d %b %Y} ({a.day_type}), {float(a.work_hours or 0):g} h",
        created_by=uid()))


# ─── my attendance ───────────────────────────────────────────────

def _leave_map(emp_ids, start, end):
    """(employee_id, date) → leave code for approved leave in the range."""
    out = {}
    q = HrLeaveRequest.query.filter(HrLeaveRequest.employee_id.in_(emp_ids or [0]),
                                    HrLeaveRequest.status == "Approved",
                                    HrLeaveRequest.from_date <= end, HrLeaveRequest.to_date >= start)
    for r in q.all():
        d = max(r.from_date, start)
        while d <= min(r.to_date, end):
            out[(r.employee_id, d)] = (r.leave_type.code if r.leave_type else "L") + ("½" if r.half_day else "")
            d += timedelta(days=1)
    return out


def _day_code(a, dt, lv, today):
    if a:
        if a.status == "Present":
            return "P"
        if a.status == "Half Day":
            return "HD"
        if a.status == "Absent":
            return "A"
        if a.status == "On Leave":
            return lv or "L"
        if a.status == "Week Off":
            return "WO"
        if a.status == "Holiday":
            return "H"
    # a weekly off / holiday inside a leave is not a leave day (leave_days() skips it too)
    if dt == "Sunday":
        return "WO"
    if dt in ("National", "Holiday"):
        return "H"
    if lv:
        return lv
    return ""


def my_attendance(args):
    me = employee_of_user(uid())
    start, end = _month(args)
    today = date.today()
    s = get_settings()
    out = {"employee": emp_brief(me), "month": start.strftime("%Y-%m"), "can_manage": is_hr(PAGE),
           "can_view_all": _can_view_all(),
           # always true now; app 1.2.0 and older says "ask HR for a site" without it
           "settings": {**s["attendance"], "allow_outside_if_no_site": True},
           "office": timing.office() if timing.follows(s, today) else None, "today": str(today), "server_time": datetime.now().isoformat()}
    if out["can_view_all"]:
        out["open_warnings"] = _open_warnings()
    if not me:
        return res("ok", out)
    rows = {a.att_date: a for a in HrAttendance.query.filter(
        HrAttendance.employee_id == me.id, HrAttendance.att_date.between(start, end)).all()}
    hol = holidays_between(start, end)
    leaves = _leave_map([me.id], start, end)
    track = tracking_from(s)
    days, summary = [], {"P": 0, "HD": 0, "A": 0, "L": 0, "H": 0, "WO": 0, "late": 0, "early": 0}
    d = start
    while d <= end:
        dt = day_type(d, s, hol)
        a = rows.get(d)
        lv = leaves.get((me.id, d))
        code = _day_code(a, dt, lv, today)
        if not code and dt == "Working" and track <= d < today and (not me.date_of_joining or d >= me.date_of_joining):
            code = "A"
        if code in summary:
            summary[code] += 1
        elif lv:
            summary["L"] += 1
        if a:
            summary["late"] += bool(a.late_minutes)
            summary["early"] += bool(a.early_minutes)
        days.append({"date": str(d), "day_type": dt, "holiday": hol[d].name if d in hol else None,
                     "code": code, "leave": lv, "record": a.to_dict() if a else None})
        d += timedelta(days=1)
    t = HrAttendance.query.filter_by(employee_id=me.id, att_date=today).first()
    out.update({
        "today_record": t.to_dict() if t else None,
        "today_type": day_type(today, s),
        "sites": [x.to_dict() for x in sites_for(me)],
        "days": days,
        "summary": summary,
        **dev.my_phone(me.id),
    })
    return res("ok", out)


def mark(data):
    me = employee_of_user(uid())
    if not me:
        return res("Your login is not linked to an employee record. Ask HR to link it on Attendance › Employee Setup.", [], 400)
    if me.employee_status == "Inactive":
        return res("Your employee record is inactive", [], 400)
    action = data.get("action")
    if action not in ("in", "out"):
        return res("Action must be in or out", [], 400)
    try:
        lat, lng = float(data.get("latitude")), float(data.get("longitude"))
    except (TypeError, ValueError):
        return res("Location not received. Allow location access in the browser and try again.", [], 400)
    acc = int(float(data.get("accuracy") or 0))
    s = get_settings()
    phone = None
    if s["attendance"]["device_lock"]:
        phone, refused = dev.check_phone(me, data)
        if refused:
            db.session.commit()              # keeps a phone freed from somebody who left
            return refused

    own = sites_for(me)
    site, dist = None, None
    # how far outside the boundary each site is, so a big site is not beaten by a nearer small one
    ranked = sorted(((distance_m(lat, lng, float(x.latitude), float(x.longitude)), x) for x in own or _active_sites()),
                    key=lambda p: (max(p[0] - p[1].radius_m, 0), p[0]))
    if ranked:
        dist, site = ranked[0]
        slack = min(acc, 50)                     # forgive a little GPS error, never more than 50 m
        if dist - slack > site.radius_m and not own:
            site, dist = None, None              # no site of their own: accepted, HR settles it
        elif dist - slack > site.radius_m:
            return res(f"You are {dist:,} m from {site.name}. Attendance can be marked within {site.radius_m:,} m "
                       f"of the site.", {"distance_m": dist, "site": site.name, "radius_m": site.radius_m}, 400)
    outside = site is None
    note = ". This place is not one of our sites, so HR will check it. Your attendance is counted." if outside else ""

    now = datetime.now()
    today = now.date()
    a = HrAttendance.query.filter_by(employee_id=me.id, att_date=today).first()
    if action == "in":
        if a and a.check_in_at:
            return res(f"Already checked in at {a.check_in_at:%I:%M %p}", a.to_dict(), 409)
        selfie, problem = dev.save_selfie(data.get("selfie"), s["attendance"]["selfie"])
        if problem:
            return res(problem, {"selfie_required": True}, 400)
        if not a:
            a = HrAttendance(employee_id=me.id, att_date=today, day_type=day_type(today, s), status="Present", source="GPS")
            db.session.add(a)
        a.check_in_at, a.check_in_lat, a.check_in_lng, a.check_in_accuracy = now, lat, lng, acc
        a.check_in_site_id, a.check_in_distance_m = (site.id if site else None), dist
        a.check_in_selfie = selfie
        if outside:
            a.site_warning = "Open"
        timing.mark(a, s)
        refused = _commit(phone, now, selfie)
        if refused:
            return refused
        if outside:
            run_in_background(_save_place, a.id, "check_in_place", lat, lng)
        msg = f"Checked in at {now:%I:%M %p}" + (f" — {site.name}" if site else "")
        if a.late_minutes:
            msg += f". Late by {timing.words(a.late_minutes)}"
        if a.day_type != "Working":
            msg += f". Today is a {'weekly off' if a.day_type == 'Sunday' else 'holiday'}: check out when you finish to claim comp-off."
        return res(msg.rstrip(".") + note if note else msg, a.to_dict())

    if not a or not a.check_in_at:
        return res("Check in first", [], 400)
    if a.check_out_at:
        return res(f"Already checked out at {a.check_out_at:%I:%M %p}", a.to_dict(), 409)
    selfie, problem = dev.save_selfie(data.get("selfie"), s["attendance"]["selfie"])
    if problem:
        return res(problem, {"selfie_required": True}, 400)
    a.check_out_at, a.check_out_lat, a.check_out_lng, a.check_out_accuracy = now, lat, lng, acc
    a.check_out_site_id, a.check_out_distance_m = (site.id if site else None), dist
    a.check_out_selfie = selfie
    if outside:
        a.site_warning = "Open"                  # also when the check-in was settled: this is another place
    credit = _apply_hours(a, s)
    refused = _commit(phone, now, selfie)
    if refused:
        return refused
    if outside:
        run_in_background(_save_place, a.id, "check_out_place", lat, lng)
    msg = f"Checked out at {now:%I:%M %p} — {float(a.work_hours or 0):g} hours"
    if a.lunch_minutes:
        msg += " without lunch"
    if a.early_minutes:
        msg += f". Left {timing.words(a.early_minutes)} early"
    if a.status == "Absent":
        msg += (f". Less than {float(s['attendance']['half_day_hours']):g} hours, so the day is marked Absent. "
                f"Ask HR if this is not right.")
    if credit:
        if a.comp_off_status == "Pending":
            _ask_comp_off(a)
            msg += f". Comp-off of {credit:g} day(s) sent for approval."
        else:
            msg += f". {credit:g} day(s) added to your leave."
    return res(msg.rstrip(".") + note if note else msg, a.to_dict())


def _commit(phone, now, selfie):
    """Save the attendance together with the phone it came from. Two people registering one phone, or
    one person two phones, at the same moment: the database lets only the first through."""
    if phone:
        phone.last_used_at = now
        db.session.add(phone)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        delete_file_from_storage(selfie)
        return res("Attendance was not saved. Please try again.", [], 409)
    return None


def _ask_comp_off(a):
    emp = a.employee
    notify(_approvers_for(emp, get_settings()), kind="hr_comp_off",
           title=f"Comp-off claim: {emp.full_name}",
           body=f"Worked {float(a.work_hours or 0):g} h on {a.att_date:%d %b %Y} ({a.day_type}). "
                f"Asks {float(a.comp_off_days):g} day(s) of leave.",
           link_path=f"{LINK}?tab=compoff",
           email_rows=[("Employee", f"{emp.full_name} ({emp.emp_code})"), ("Date", f"{a.att_date:%d %b %Y}"),
                       ("Day", a.day_type), ("Hours", f"{float(a.work_hours or 0):g}"),
                       ("Leave credit", f"{float(a.comp_off_days):g} day(s)")])


# ─── HR register ─────────────────────────────────────────────────

def register(args):
    if not _can_view_all():
        return _deny()
    start, end = _month(args)
    today = date.today()
    s = get_settings()
    q = Employee.query.filter(Employee.employee_status != "Inactive")
    if args.get("department"):
        q = q.filter(Employee.department == args["department"])
    emps = q.order_by(Employee.full_name).all()
    ids = [e.id for e in emps]
    recs = {(a.employee_id, a.att_date): a for a in HrAttendance.query.filter(
        HrAttendance.employee_id.in_(ids or [0]), HrAttendance.att_date.between(start, end)).all()}
    hol = holidays_between(start, end)
    leaves = _leave_map(ids, start, end)
    track = tracking_from(s)
    dates = []
    d = start
    while d <= end:
        dates.append({"date": str(d), "day_type": day_type(d, s, hol), "holiday": hol[d].name if d in hol else None})
        d += timedelta(days=1)
    rows = []
    for e in emps:
        cells, tot = {}, {"P": 0, "HD": 0, "A": 0, "L": 0, "OT": 0, "late": 0, "early": 0}
        for x in dates:
            dd = to_date(x["date"])
            a = recs.get((e.id, dd))
            lv = leaves.get((e.id, dd))
            code = _day_code(a, x["day_type"], lv, today)
            if not code and x["day_type"] == "Working" and track <= dd < today and (not e.date_of_joining or dd >= e.date_of_joining):
                code = "A"
            if a and x["day_type"] != "Working" and a.check_in_at and a.status in WORKED:
                code = "OT"
                tot["OT"] += 1
            elif code in tot:
                tot[code] += 1
            elif lv:
                tot["L"] += 1
            if a:
                tot["late"] += bool(a.late_minutes)
                tot["early"] += bool(a.early_minutes)
            cells[x["date"]] = {"code": code, "id": a.id if a else None, "status": a.status if a else None,
                                "in": a.check_in_at.strftime("%H:%M") if a and a.check_in_at else None,
                                "out": a.check_out_at.strftime("%H:%M") if a and a.check_out_at else None,
                                "hours": float(a.work_hours) if a and a.work_hours is not None else None,
                                "late": a.late_minutes if a else None, "early": a.early_minutes if a else None,
                                "lunch": a.lunch_minutes if a else None,
                                "src": a.source if a else None, "remarks": a.remarks if a else None,
                                "warning": a.site_warning if a else None,
                                "in_selfie": https_url(a.check_in_selfie) if a else None,
                                "out_selfie": https_url(a.check_out_selfie) if a else None}
        rows.append({**emp_brief(e), "cells": cells, "totals": tot})
    return res("ok", {"month": start.strftime("%Y-%m"), "dates": dates, "rows": rows, "can_manage": is_hr(PAGE),
                      "tracking_from": str(track), "timing": timing.follows(s, end)})


def day_view(args):
    if not _can_view_all():
        return _deny()
    d = to_date(args.get("date")) or date.today()
    emps = Employee.query.filter(Employee.employee_status != "Inactive").order_by(Employee.full_name).all()
    recs = {a.employee_id: a for a in HrAttendance.query.filter_by(att_date=d).all()}
    leaves = _leave_map([e.id for e in emps], d, d)
    rows = []
    for e in emps:
        a = recs.get(e.id)
        rows.append({**emp_brief(e), "record": a.to_dict() if a else None, "leave": leaves.get((e.id, d))})
    return res("ok", {"date": str(d), "day_type": day_type(d), "rows": rows})


def _at(d, hhmm):
    if not hhmm:
        return None
    try:
        h, m = [int(x) for x in str(hhmm).split(":")[:2]]
        return datetime.combine(d, time(h, m))
    except (ValueError, TypeError):
        raise ValueError(f"Time '{hhmm}' is not HH:MM")


def save_record(data):
    """HR enters or corrects a day. Remarks are required so the change is explained."""
    if not is_hr(PAGE):
        return _deny()
    emp = Employee.query.get(int(data.get("employee_id") or 0))
    d = to_date(data.get("att_date"))
    status = data.get("status")
    remarks = (data.get("remarks") or "").strip()
    if not emp or not d:
        return res("Employee and date are required", [], 400)
    if _is_me(emp):
        return res(OWN, [], 403)
    if d > date.today():
        return res("Cannot mark attendance for a future date", [], 400)
    if status not in DAY_STATUSES:
        return res(f"Status must be one of {', '.join(DAY_STATUSES)}", [], 400)
    if not remarks:
        return res("Remarks are required when HR enters or changes attendance", [], 400)
    try:
        cin, cout = _at(d, data.get("check_in")), _at(d, data.get("check_out"))
    except ValueError as e:
        return res(str(e), [], 400)
    if cin and cout and cout <= cin:
        return res("Out time must be after In time", [], 400)
    s = get_settings()
    a = HrAttendance.query.filter_by(employee_id=emp.id, att_date=d).first()
    if not a:
        a = HrAttendance(employee_id=emp.id, att_date=d)
        db.session.add(a)
    if a.comp_off_status == "Approved" and (cin != a.check_in_at or cout != a.check_out_at or status not in WORKED):
        return res("Comp-off for this day is already credited. Reverse it from the Leave balance first.", [], 409)
    a.day_type = day_type(d, s)
    a.status, a.check_in_at, a.check_out_at = status, cin, cout
    a.source, a.remarks, a.edited_by = "HR", remarks, uid()
    if a.site_warning == "Open":
        _settle(a, remarks)                      # HR looked at the day and wrote why
    db.session.flush()
    if a.comp_off_status == "Pending":           # claimed again below when the day still counts as worked
        a.comp_off_status, a.comp_off_days = None, None
    credit = None
    if status in WORKED:
        credit = _apply_hours(a, s)
    else:
        timing.mark(a, s)                        # takes the lunch off; a day not worked is neither late nor early
        a.work_hours, a.late_minutes, a.early_minutes = _hours(a), None, None
    db.session.commit()
    if credit and a.comp_off_status == "Pending":
        _ask_comp_off(a)
    return res("Attendance saved" + (f" — comp-off {credit:g} day(s) {a.comp_off_status.lower()}" if credit else ""), a.to_dict())


# ─── marked outside every site ───────────────────────────────────

def _is_me(emp):
    return bool(emp) and is_own(emp.id)


def warnings(args):
    if not _can_view_all():
        return _deny()
    status = args.get("status") if args.get("status") in ("Open", "Settled") else "Open"
    rows = (HrAttendance.query.filter_by(site_warning=status)
            .order_by(HrAttendance.att_date.desc(), HrAttendance.id.desc()).limit(500).all())
    return res("ok", {"rows": [a.to_dict() for a in rows], "open": _open_warnings(), "can_manage": is_hr(PAGE)})


def settle_warning(att_id, data):
    if not is_hr(PAGE):
        return _deny()
    a = HrAttendance.query.filter_by(id=att_id).with_for_update().first()
    if not a or not a.site_warning:
        return res("Warning not found", [], 404)
    if a.site_warning != "Open":
        return res("This warning is already settled", [], 409)
    if _is_me(a.employee):
        return res("You cannot settle your own warning. Another HR person must do it.", [], 403)
    reason = (data.get("reason") or "").strip()
    if not reason:
        return res("Write the reason", [], 400)
    _settle(a, reason[:500])
    db.session.commit()
    return res("Warning settled", a.to_dict())


# ─── comp-off ────────────────────────────────────────────────────

def _can_decide_comp_off(a):
    return is_hr(PAGE) or perm(PAGE, "APPROVER") or uid() in _approvers_for(a.employee, get_settings())


_PRIVATE = [f"check_{w}_{k}" for w in ("in", "out") for k in ("selfie", "place", "lat", "lng", "accuracy")]


def comp_offs(args):
    status = args.get("status") or "Pending"
    q = HrAttendance.query.filter(HrAttendance.comp_off_status.isnot(None))
    if status != "All":
        q = q.filter(HrAttendance.comp_off_status == status)
    rows = [a.to_dict() for a in q.order_by(HrAttendance.att_date.desc()).limit(500).all() if _can_decide_comp_off(a)]
    if not _can_view_all():                      # a manager decides on the hours; photos and places are for HR
        for r in rows:
            for k in _PRIVATE:
                r.pop(k, None)
    return res("ok", rows)


def decide_comp_off(att_id, data):
    a = HrAttendance.query.get(att_id)
    if not a or not a.comp_off_status:
        return res("Comp-off claim not found", [], 404)
    if not _can_decide_comp_off(a):
        return res("You cannot decide this comp-off", [], 403)
    if _is_me(a.employee):
        return res(OWN, [], 403)
    if a.comp_off_status != "Pending":
        return res(f"Already {a.comp_off_status}", [], 409)
    action = data.get("action")
    remarks = (data.get("remarks") or "").strip()
    if action == "approve":
        if data.get("days") not in (None, ""):
            try:
                days = float(data["days"])
            except (TypeError, ValueError):
                return res("Days must be a number", [], 400)
            if days <= 0 or days > 3:
                return res("Comp-off days must be between 0.5 and 3", [], 400)
            a.comp_off_days = days
        if not a.comp_off_leave_type_id or not HrLeaveType.query.get(a.comp_off_leave_type_id):
            return res("Set the leave type for comp-off on Leave › Settings", [], 400)
        _credit(a, remarks or None)
    elif action == "reject":
        if not remarks:
            return res("Give a reason for rejecting", [], 400)
        a.comp_off_status, a.comp_off_remarks = "Rejected", remarks
        a.comp_off_decided_by, a.comp_off_decided_at = uid(), datetime.now()
    else:
        return res("Action must be approve or reject", [], 400)
    db.session.commit()
    u = user_of_employee(a.employee)
    if u:
        notify([u.id], kind="hr_comp_off", title=f"Comp-off {a.comp_off_status.lower()}",
               body=f"{a.att_date:%d %b %Y}: {float(a.comp_off_days or 0):g} day(s)"
                    + (f" added to {a.comp_off_leave_type.name}" if a.comp_off_status == "Approved" and a.comp_off_leave_type else "")
                    + (f". {remarks}" if remarks else ""),
               link_path="/hr-management/admin/leave")
    return res(f"Comp-off {a.comp_off_status.lower()}", a.to_dict())


# ─── sites ───────────────────────────────────────────────────────

def list_sites():
    counts = dict(db.session.query(HrSiteMember.site_id, db.func.count(HrSiteMember.id)).group_by(HrSiteMember.site_id).all())
    rows = (HrAttendanceSite.query.filter(HrAttendanceSite.deleted_at.is_(None))
            .order_by(HrAttendanceSite.is_active.desc(), HrAttendanceSite.name).all())
    return res("ok", [x.to_dict(members=counts.get(x.id, 0)) for x in rows])


def find_site_places(data):
    """Points for what HR typed: coordinates, a Google Maps link or an address."""
    if not is_hr(PAGE):
        return _deny()
    try:
        return res("ok", geo.find_places(data.get("text")))
    except ValueError as e:
        return res(str(e), [], 400)


def save_site(data, site_id=None):
    if not is_hr(PAGE):
        return _deny()
    name = (data.get("name") or "").strip()
    lat, lng = geo.parse_coord(data.get("latitude"), "lat"), geo.parse_coord(data.get("longitude"), "lng")
    if lat is None:                     # both numbers (or a map link) pasted into the first box
        lat, lng = geo.parse_point(data.get("latitude")) or (None, lng)
    if lat is None or lng is None:
        return res("Latitude and longitude are not clear. Write them like 22.5726 and 88.3639, "
                   "or choose the place on the map", [], 400)
    try:
        radius = int(float(data.get("radius_m") or 0))
    except (TypeError, ValueError):
        radius = 0
    if not name:
        return res("Site name is required", [], 400)
    if radius < 20 or radius > 5000:
        return res("Boundary radius must be between 20 m and 5,000 m", [], 400)
    x = HrAttendanceSite.query.get(site_id) if site_id else HrAttendanceSite(created_by=uid())
    if site_id and (not x or x.deleted_at):
        return res("Site not found", [], 404)
    if "project_id" in data:                     # not sent by app 1.2.0 and older: keep it
        try:
            project_id = int(data["project_id"]) if data["project_id"] else None
        except (TypeError, ValueError):
            project_id = 0
        if project_id is not None and not db.session.get(Project, project_id):
            return res("Project not found", [], 400)
        x.project_id = project_id
    x.name, x.latitude, x.longitude, x.radius_m = name, lat, lng, radius
    x.address = (data.get("address") or "").strip() or None
    if "is_active" in data:
        x.is_active = bool(data["is_active"])
    db.session.add(x)
    db.session.commit()
    return res("Site saved", x.to_dict())


def delete_site(site_id):
    """Remove a site. One that attendance was marked at is hidden, so old days keep its name."""
    if not is_hr(PAGE):
        return _deny()
    x = db.session.get(HrAttendanceSite, site_id)
    if not x or x.deleted_at:
        return res("Site not found", [], 404)
    used = db.session.query(HrAttendance.id).filter(
        db.or_(HrAttendance.check_in_site_id == x.id, HrAttendance.check_out_site_id == x.id)).first()
    HrSiteMember.query.filter_by(site_id=x.id).delete(synchronize_session=False)
    if used:
        x.is_active, x.deleted_at = False, datetime.now()
    else:
        db.session.delete(x)
    try:
        db.session.commit()
    except IntegrityError:                       # somebody checked in there just now
        db.session.rollback()
        return res("The site was used just now. Press Delete again.", [], 409)
    return res("Site deleted" + (". Old attendance keeps its name." if used else ""), {"id": site_id})


def site_projects():
    """Projects a site can belong to, with the location saved on the project."""
    if not is_hr(PAGE):
        return _deny()
    return res("ok", [{"id": p.id, "code": p.project_code, "name": p.project_name, "latitude": p.site_latitude,
                       "longitude": p.site_longitude, "radius_m": p.site_radius_m}
                      for p in Project.query.order_by(Project.project_code).all()])


# ─── employee setup: login link + sites ──────────────────────────

def setup(args):
    if not is_hr(PAGE):
        return _deny()
    emps = Employee.query.filter(Employee.employee_status != "Inactive").order_by(Employee.full_name).all()
    members = {}
    for m in HrSiteMember.query.all():
        members.setdefault(m.employee_id, []).append(m.site_id)
    users = {u.id: u for u in User.query.all()}
    sites = _active_sites()
    active = {x.id for x in sites}
    codes = {}
    for user_id, pid, code in (db.session.query(ProjectUserRole.user_id, Project.id, Project.project_code)
                               .join(Project, Project.id == ProjectUserRole.project_id).distinct()):
        codes.setdefault(user_id, {})[pid] = code
    rows = []
    for e in emps:
        linked = user_of_employee(e)
        mgr = users.get(e.reporting_manager_id)
        mine = codes.get(linked.id, {}) if linked else {}
        by_project = [x.id for x in sites if x.project_id in mine]
        given = [i for i in members.get(e.id, []) if i in active]
        rows.append({**emp_brief(e), "site_ids": given, "project_site_ids": by_project,
                     "projects": sorted(c or "" for c in mine.values()), "no_site": not (by_project or given),
                     "login": {"id": linked.id, "username": linked.username} if linked else None,
                     "login_by": "link" if e.user_id else ("code" if linked else None),
                     "manager": mgr.username if mgr else None})
    return res("ok", {"rows": rows, "sites": [x.to_dict() for x in sites]})


def save_setup(emp_id, data):
    if not is_hr(PAGE):
        return _deny()
    e = Employee.query.get(emp_id)
    if not e:
        return res("Employee not found", [], 404)
    if _is_me(e):
        return res(OWN, [], 403)
    if "user_id" in data:
        from app.modules.hr.employee import user_link
        u_id = int(data["user_id"]) if data.get("user_id") else None
        if u_id != e.user_id:
            try:
                if e.user_id:
                    user_link.unlink_employee(e)
                if u_id:
                    u = User.query.get(u_id)
                    if not u:
                        return res("Login not found", [], 404)
                    user_link.link(u, e)
            except user_link.LinkError as err:
                db.session.rollback()
                return res(str(err), [], 409)
    if "reporting_manager_id" in data:
        e.reporting_manager_id = int(data["reporting_manager_id"]) if data.get("reporting_manager_id") else None
    if "site_ids" in data:
        want = {int(x) for x in data.get("site_ids") or []}
        HrSiteMember.query.filter(HrSiteMember.employee_id == e.id, ~HrSiteMember.site_id.in_(want or {0})).delete(
            synchronize_session=False)
        have = {m.site_id for m in HrSiteMember.query.filter_by(employee_id=e.id).all()}
        for sid in want - have:
            db.session.add(HrSiteMember(site_id=sid, employee_id=e.id))
    db.session.commit()
    return res("Saved", {"id": e.id})

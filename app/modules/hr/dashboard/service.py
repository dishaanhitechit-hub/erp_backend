"""
HR dashboard: one page, two views.

  HR view   (an HR login, app/modules/hr/access.py)
            every employee, filtered by project (from the linked login's project roles) and department
  My view   everyone else, and HR on "My HR": only the logged-in user's own employee record

Self-service data is always looked up from the token's user, never from an id sent by the browser.
"""
from datetime import date, timedelta

from app.extensions import db
from app.models.employee import Employee
from app.models.hr_time import HrAttendance, HrAttendanceSite, HrHoliday, HrLeaveRequest
from app.models.payrollModel import PayrollEntry, PayrollRun
from app.models.project import Project
from app.models.project_role import ProjectUserRole
from app.models.user import User
from app.modules.hr.access import in_hr
from app.modules.hr.timeoff.common import (day_type, emp_brief, employee_of_user, get_settings, holidays_between,
                                           is_hr, perm, uid)
from app.response import res

NO_PROJECT = "none"


def hr_access():
    """(can see the HR view, can edit HR records)"""
    return in_hr(), is_hr("employee_management")


def dashboard(args):
    view, edit = hr_access()
    want = (args.get("view") or ("hr" if view else "self")).lower()
    if want == "hr" and view:
        return res("ok", {"mode": "hr", "can_hr": True, "can_edit": edit, **_hr_view(args)})
    return res("ok", {"mode": "self", "can_hr": view, "can_edit": edit, **_self_view()})


# ─── helpers ─────────────────────────────────────────────────────

def _projects_of_users(user_ids):
    """{user_id: [ {id, code, name} ]} from project roles."""
    out = {}
    if not user_ids:
        return out
    rows = (db.session.query(ProjectUserRole.user_id, Project.id, Project.project_code, Project.project_name)
            .join(Project, Project.id == ProjectUserRole.project_id)
            .filter(ProjectUserRole.user_id.in_(list(user_ids))).distinct().all())
    for u, pid, code, name in rows:
        lst = out.setdefault(u, [])
        if not any(p["id"] == pid for p in lst):
            lst.append({"id": pid, "code": code, "name": name})
    return out


def _next_date(d, ref):
    """Next yearly occurrence of month/day d on or after ref (29 Feb → 28 Feb in other years)."""
    for y in (ref.year, ref.year + 1):
        try:
            n = d.replace(year=y)
        except ValueError:
            n = date(y, 2, 28)
        if n >= ref:
            return n
    return None


def _leave_today(emp_ids, d):
    if not emp_ids:
        return []
    return (HrLeaveRequest.query.filter(HrLeaveRequest.employee_id.in_(emp_ids), HrLeaveRequest.status == "Approved",
                                        HrLeaveRequest.from_date <= d, HrLeaveRequest.to_date >= d).all())


# ─── HR view ─────────────────────────────────────────────────────

def filtered_employees(args):
    """The employees the project and department filters leave, and what those filters can offer."""
    project = (args.get("project_id") or "").strip()
    dept = (args.get("department") or "").strip()

    all_emps = Employee.query.filter(Employee.employee_status != "Inactive").order_by(Employee.full_name).all()
    proj_map = _projects_of_users({e.user_id for e in all_emps if e.user_id})

    # project filter list, with head-count
    counts, no_proj = {}, 0
    for e in all_emps:
        ps = proj_map.get(e.user_id, []) if e.user_id else []
        if not ps:
            no_proj += 1
        for p in ps:
            c = counts.setdefault(p["id"], {**p, "count": 0})
            c["count"] += 1
    projects = sorted(counts.values(), key=lambda p: (p["name"] or p["code"] or "").lower())
    departments = sorted({e.department for e in all_emps if e.department})

    def keep(e):
        ps = proj_map.get(e.user_id, []) if e.user_id else []
        if project == NO_PROJECT and ps:
            return False
        if project and project != NO_PROJECT and not any(str(p["id"]) == project for p in ps):
            return False
        return not dept or e.department == dept
    emps = [e for e in all_emps if keep(e)]
    return {"emps": emps, "proj_map": proj_map, "projects": projects, "no_project": no_proj, "departments": departments,
            "project": project, "department": dept}


def _hr_view(args):
    today = date.today()
    s = get_settings()
    f = filtered_employees(args)
    emps, proj_map, projects, no_proj, departments = (f[k] for k in ("emps", "proj_map", "projects", "no_project", "departments"))
    project, dept = f["project"], f["department"]
    ids = [e.id for e in emps]
    by_id = {e.id: e for e in emps}

    # today
    dtype = day_type(today, s)
    att = {a.employee_id: a for a in HrAttendance.query.filter(HrAttendance.att_date == today,
                                                               HrAttendance.employee_id.in_(ids or [0])).all()}
    on_leave = {r.employee_id: r for r in _leave_today(ids, today)}
    present = [i for i, a in att.items() if a.status in ("Present", "Half Day") or a.check_in_at]
    not_marked = [i for i in ids if i not in att and i not in on_leave
                  and (not by_id[i].date_of_joining or by_id[i].date_of_joining <= today)] if dtype == "Working" else []

    sites = {x.id: x.name for x in HrAttendanceSite.query.all()}
    by_site = {}
    for i in present:
        a = att[i]
        name = sites.get(a.check_in_site_id) or ("Entered by HR" if a.source == "HR" else "No site")
        by_site[name] = by_site.get(name, 0) + 1

    # waiting for action
    pend_leave = HrLeaveRequest.query.filter(HrLeaveRequest.status == "Pending",
                                             HrLeaveRequest.employee_id.in_(ids or [0])).count()
    pend_co = HrAttendance.query.filter(HrAttendance.comp_off_status == "Pending",
                                        HrAttendance.employee_id.in_(ids or [0])).count()
    from app.models.onboarding import OnboardingTask
    from app.models.employee_exit import EmployeeExit
    onb_open = (db.session.query(OnboardingTask.employee_id).filter(OnboardingTask.employee_id.in_(ids or [0]),
                                                                     OnboardingTask.status == "Pending")
                .distinct().count())
    exits = (EmployeeExit.query.filter(EmployeeExit.employee_id.in_(ids or [0]),
                                       ~EmployeeExit.status.in_(["Paid", "Cancelled"])).all())

    # coming up (30 days)
    horizon = today + timedelta(days=30)
    probation, birthdays, anniversaries = [], [], []
    for e in emps:
        if e.probation_end_date and not e.confirmation_date and e.probation_end_date <= horizon:
            probation.append({**emp_brief(e), "date": str(e.probation_end_date),
                              "overdue": e.probation_end_date < today})
        if e.date_of_birth:
            n = _next_date(e.date_of_birth, today)
            if n and n <= horizon:
                birthdays.append({**emp_brief(e), "date": str(n)})
        if e.date_of_joining and e.date_of_joining < today:
            n = _next_date(e.date_of_joining, today)
            if n and n <= horizon and n.year > e.date_of_joining.year:
                anniversaries.append({**emp_brief(e), "date": str(n), "years": n.year - e.date_of_joining.year})
    for lst in (probation, birthdays, anniversaries):
        lst.sort(key=lambda x: x["date"])
    # WhatsApp birthday wish: 1 = already sent today (by itself in the morning, by HR or by the script)
    from app.modules.hr.notices.service import birthday_wished
    wished = birthday_wished([b["id"] for b in birthdays if b["date"] == str(today)])
    for b in birthdays:
        b["wished"], b["wish_status"] = (1 if b["id"] in wished else 0), wished.get(b["id"])
    holidays = [{"date": str(h.holiday_date), "name": h.name, "type": h.holiday_type} for h in
                HrHoliday.query.filter(HrHoliday.holiday_date.between(today, today + timedelta(days=60)))
                .order_by(HrHoliday.holiday_date).all()]

    # on leave this week
    week_end = today + timedelta(days=6)
    week = (HrLeaveRequest.query.filter(HrLeaveRequest.employee_id.in_(ids or [0]), HrLeaveRequest.status == "Approved",
                                        HrLeaveRequest.from_date <= week_end, HrLeaveRequest.to_date >= today)
            .order_by(HrLeaveRequest.from_date).all())

    # departments
    dept_rows = {}
    for e in emps:
        k = e.department or "-"
        r = dept_rows.setdefault(k, {"department": k, "headcount": 0, "present": 0, "on_leave": 0})
        r["headcount"] += 1
        r["present"] += 1 if e.id in present else 0
        r["on_leave"] += 1 if e.id in on_leave else 0

    # payroll this month / last run
    run = (PayrollRun.query.filter_by(year=today.year, month=today.month).first()
           or PayrollRun.query.order_by(PayrollRun.year.desc(), PayrollRun.month.desc()).first())
    payroll = None
    if run and perm("payroll", "VIEW"):
        ents = PayrollEntry.query.filter(PayrollEntry.payroll_run_id == run.id,
                                         PayrollEntry.employee_id.in_(ids or [0])).all()
        payroll = {"month": run.month, "year": run.year, "run_status": run.status, "employees": len(ents),
                   "net": round(sum(float(x.net_pay or 0) for x in ents), 2),
                   "paid": sum(1 for x in ents if x.status == "Paid"),
                   "pending": sum(1 for x in ents if x.status != "Paid")}
    statutory = None
    if is_hr("statutory_compliance") or perm("statutory_compliance", "VIEW"):
        from app.modules.hr.timeoff.statutory_service import year_view
        body, code = year_view({"year": today.year})
        if code == 200:
            statutory = body["data"]["summary"]

    def person(e, **extra):
        d = emp_brief(e)
        d["projects"] = [p["code"] or p["name"] for p in (proj_map.get(e.user_id, []) if e.user_id else [])]
        d.update(extra)
        return d

    today_rows = []
    for e in emps:
        a = att.get(e.id)
        lv = on_leave.get(e.id)
        st = ("On leave" if lv else (a.status if a else ("Not marked" if e.id in not_marked else "-")))
        today_rows.append(person(e, today=st,
                                 check_in=a.check_in_at.isoformat() if a and a.check_in_at else None,
                                 check_out=a.check_out_at.isoformat() if a and a.check_out_at else None,
                                 site=sites.get(a.check_in_site_id) if a else None,
                                 leave=(lv.leave_type.name if lv and lv.leave_type else None)))

    return {
        "today": str(today), "day_type": dtype,
        "filters": {"project_id": project, "department": dept},
        "projects": projects, "no_project_count": no_proj, "departments": departments,
        "figures": {
            "headcount": len(emps),
            "on_notice": sum(1 for e in emps if e.employee_status == "On Notice"),
            "present": len(present), "on_leave": len(on_leave), "not_marked": len(not_marked),
            "without_login": sum(1 for e in emps if not e.user_id),
            "joined_this_month": sum(1 for e in emps if e.date_of_joining and e.date_of_joining >= today.replace(day=1)),
        },
        "pending": {"leave": pend_leave, "comp_off": pend_co, "onboarding": onb_open, "exits": len(exits)},
        "by_site": [{"site": k, "count": v} for k, v in sorted(by_site.items(), key=lambda kv: -kv[1])],
        "departments_today": sorted(dept_rows.values(), key=lambda r: -r["headcount"]),
        "on_leave_week": [{**r.to_dict(), "department": by_id[r.employee_id].department} for r in week],
        "probation": probation, "birthdays": birthdays, "anniversaries": anniversaries, "holidays": holidays,
        "exits": [x.to_dict() for x in exits] if perm("employee_fnf", "VIEW") else [],   # settlement figures
        "payroll": payroll, "statutory": statutory,
        "people": today_rows,
    }


# ─── my view ─────────────────────────────────────────────────────

def _self_view():
    me_uid = uid()
    user = User.query.get(me_uid)
    me = employee_of_user(me_uid)
    today = date.today()
    s = get_settings()
    out = {"today": str(today), "day_type": day_type(today, s), "employee": None,
           "user": {"id": user.id, "username": user.username, "email": user.email} if user else None}
    hol = [{"date": str(h.holiday_date), "name": h.name, "type": h.holiday_type} for h in
           HrHoliday.query.filter(HrHoliday.holiday_date.between(today, today + timedelta(days=90)))
           .order_by(HrHoliday.holiday_date).limit(6).all()]
    out["holidays"] = hol
    if not me:
        return out

    from app.modules.hr.timeoff.leave_service import balances, _approval_rows
    from app.modules.hr.timeoff.attendance_service import my_attendance, sites_for, _can_decide_comp_off

    mgr = User.query.get(me.reporting_manager_id) if me.reporting_manager_id else None
    out["employee"] = {**emp_brief(me), "work_location": me.work_location, "employment_type": me.employment_type,
                       "probation_end_date": str(me.probation_end_date) if me.probation_end_date else None,
                       "confirmation_date": str(me.confirmation_date) if me.confirmation_date else None,
                       "manager": mgr.username if mgr else None,
                       "projects": _projects_of_users([me_uid]).get(me_uid, [])}

    t = HrAttendance.query.filter_by(employee_id=me.id, att_date=today).first()
    out["today_record"] = t.to_dict() if t else None
    out["sites"] = len(sites_for(me))
    body, _ = my_attendance({})
    out["month_summary"] = body["data"].get("summary")
    out["balances"] = [b for b in balances(me, today.year) if b.get("balance") or b.get("credited") or b.get("taken")]
    reqs = (HrLeaveRequest.query.filter(HrLeaveRequest.employee_id == me.id)
            .order_by(HrLeaveRequest.id.desc()).limit(6).all())
    out["requests"] = [r.to_dict() for r in reqs]

    # payslips (own only)
    rows = (db.session.query(PayrollEntry, PayrollRun).join(PayrollRun, PayrollRun.id == PayrollEntry.payroll_run_id)
            .filter(PayrollEntry.employee_id == me.id)
            .order_by(PayrollRun.year.desc(), PayrollRun.month.desc()).limit(12).all())
    out["payslips"] = [{"id": e.id, "month": r.month, "year": r.year, "gross": float(e.gross or 0),
                        "deductions": float(e.total_deductions or 0), "net_pay": float(e.net_pay or 0),
                        "lop": float(e.lop or 0), "status": e.status} for e, r in rows]

    # letters given to me (issued or later)
    from app.models.hr_letter import HrLetter
    out["letters"] = [{"id": l.id, "ref_no": l.ref_no, "letter_type": l.letter_type, "status": l.status,
                       "letter_date": str(l.letter_date) if l.letter_date else None, "print_uuid": l.print_uuid}
                      for l in HrLetter.query.filter(HrLetter.employee_id == me.id,
                                                     HrLetter.status.in_(["Issued", "Accepted", "Declined"]))
                      .order_by(HrLetter.id.desc()).all()]

    # my team (I am their reporting manager)
    team = Employee.query.filter(Employee.reporting_manager_id == me_uid,
                                 Employee.employee_status != "Inactive").order_by(Employee.full_name).all()
    if team:
        tids = [e.id for e in team]
        tatt = {a.employee_id: a for a in HrAttendance.query.filter(HrAttendance.att_date == today,
                                                                    HrAttendance.employee_id.in_(tids)).all()}
        tleave = {r.employee_id: r for r in _leave_today(tids, today)}
        out["team"] = [{**emp_brief(e),
                        "today": "On leave" if e.id in tleave else (tatt[e.id].status if e.id in tatt else "Not marked"),
                        "check_in": tatt[e.id].check_in_at.isoformat() if e.id in tatt and tatt[e.id].check_in_at else None}
                       for e in team]
    out["approvals"] = {
        "leave": len(_approval_rows()),
        "comp_off": sum(1 for a in HrAttendance.query.filter(HrAttendance.comp_off_status == "Pending").all()
                        if _can_decide_comp_off(a)),
    }
    return out


def my_payslip(entry_id):
    """One payslip, only if it is the logged-in user's own."""
    me = employee_of_user(uid())
    e = PayrollEntry.query.get(entry_id)
    if not me or not e or e.employee_id != me.id:
        return res("Payslip not found", {}, 404)
    run = PayrollRun.query.get(e.payroll_run_id)
    d = e.to_dict()
    d.update({"month": run.month if run else None, "year": run.year if run else None})
    return res("ok", d)

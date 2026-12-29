"""Calendar on the HR dashboard (HR login only): who was present, absent or on leave each day, interviews,
and the dates HR has to remember. Same project / department filter as the rest of the dashboard, and one
employee can be picked to see only their days.

Interviews belong to a vacancy, not to a project: only the department filter applies to them.
"""
from datetime import date, timedelta

from app.cloudinary_uploader import https_url
from app.extensions import db
from app.models.employee_exit import EmployeeExit
from app.models.hr_time import HrAttendance, HrAttendanceSite, HrLeaveRequest
from app.models.recruitment import Candidate, Interview, JobOpening
from app.modules.hr.access import in_hr
from app.modules.hr.timeoff.common import day_type, emp_brief, get_settings, holidays_between, to_date, tracking_from
from app.response import res

COUNTS = ("present", "half", "absent", "leave")


def _denied():
    return None if in_hr() else res("Only an HR login can see this", {}, 403)


def _people(args):
    from .service import filtered_employees
    emps = filtered_employees(args)["emps"]
    one = str(args.get("employee_id") or "").strip()
    return [e for e in emps if str(e.id) == one] if one else emps


class _Days:
    """Attendance and leave of these people between two dates."""

    def __init__(self, emps, start, end):
        self.s = get_settings()
        self.holidays = holidays_between(start, end)
        self.track = tracking_from(self.s)
        self.today = date.today()
        ids = [e.id for e in emps] or [0]
        A = HrAttendance
        self.att = {(r.employee_id, r.att_date): r for r in db.session.query(
            A.id, A.employee_id, A.att_date, A.status, A.check_in_at, A.check_out_at, A.work_hours, A.check_in_site_id,
            A.check_in_place, A.check_in_selfie, A.late_minutes, A.early_minutes, A.site_warning, A.source, A.remarks)
            .filter(A.employee_id.in_(ids), A.att_date.between(start, end))}
        self.leave, self.pending = {}, {}
        for r in (HrLeaveRequest.query.filter(HrLeaveRequest.employee_id.in_(ids), HrLeaveRequest.status.in_(("Approved", "Pending")),
                                              HrLeaveRequest.from_date <= end, HrLeaveRequest.to_date >= start)):
            d = max(r.from_date, start)
            while d <= min(r.to_date, end):
                if self.type(d) == "Working":        # offs and holidays inside a leave are not leave days
                    (self.leave if r.status == "Approved" else self.pending)[(r.employee_id, d)] = r
                d += timedelta(days=1)

    def type(self, d):
        return day_type(d, self.s, self.holidays)

    def state(self, e, d):
        """present / half / absent / leave / unmarked (today, not come yet) / None. Same rules as the Register."""
        a = self.att.get((e.id, d))
        if a:
            return {"Half Day": "half", "Absent": "absent", "On Leave": "leave", "Present": "present"}.get(a.status)
        if (e.id, d) in self.leave:
            return "leave"
        if self.type(d) != "Working" or d < self.track or (e.date_of_joining and d < e.date_of_joining):
            return None
        return "absent" if d < self.today else "unmarked" if d == self.today else None


def _events(emps, args, start, end):
    """[{date, kind, title, …}] of everything that is not attendance."""
    from .service import _next_date
    out = []

    def add(d, kind, title, **extra):
        out.append({"date": str(d), "kind": kind, "title": title, **extra})

    for e in emps:
        who = {"employee_id": e.id, "sub": " · ".join(x for x in (e.emp_code, e.department) if x)}
        if e.date_of_birth:
            d = _next_date(e.date_of_birth, start)
            if d and d <= end:
                add(d, "birthday", f"{e.full_name}: birthday", **who)
        if e.date_of_joining:
            if start <= e.date_of_joining <= end:
                add(e.date_of_joining, "joining", f"{e.full_name} joins", **who)
            else:
                d = _next_date(e.date_of_joining, start)
                if d and d <= end and d.year > e.date_of_joining.year:
                    n = d.year - e.date_of_joining.year
                    add(d, "anniversary", f"{e.full_name}: {n} year{'' if n == 1 else 's'} with us", **who)
        if e.probation_end_date and not e.confirmation_date and start <= e.probation_end_date <= end:
            add(e.probation_end_date, "probation", f"{e.full_name}: probation ends", **who)
    names = {e.id: e for e in emps}
    for x in EmployeeExit.query.filter(EmployeeExit.employee_id.in_(list(names) or [0]), EmployeeExit.status != "Cancelled",
                                       EmployeeExit.last_working_day.between(start, end)):
        e = names[x.employee_id]
        add(x.last_working_day, "exit", f"{e.full_name}: last working day", employee_id=e.id, sub=e.emp_code)

    if not args.get("employee_id"):
        dept = (args.get("department") or "").strip()
        q = (db.session.query(Interview, Candidate, JobOpening).join(Candidate, Candidate.id == Interview.candidate_id)
             .outerjoin(JobOpening, JobOpening.id == Candidate.job_opening_id)
             .filter(Interview.scheduled_date.between(start, end)))
        jobs = JobOpening.query.filter(JobOpening.status == "Open", JobOpening.deadline.between(start, end))
        if dept:
            q, jobs = q.filter(JobOpening.department == dept), jobs.filter(JobOpening.department == dept)
        for iv, c, job in q:
            add(iv.scheduled_date, "interview", f"Interview: {c.name}", time=iv.scheduled_time, status=iv.status,
                candidate_id=c.id, job=job.title if job else None, round=iv.round_name, mode=iv.mode,
                interviewer=iv.interviewer, mobile=c.mobile, decision=iv.decision)
        for j in jobs:
            add(j.deadline, "deadline", f"{j.title}: last day to apply", sub=j.department)
    first = {"interview": 0, "exit": 1, "probation": 2, "joining": 3, "deadline": 4}
    return sorted(out, key=lambda x: (x["date"], first.get(x["kind"], 9), x.get("time") or "99", x["title"]))


def month(args):
    denied = _denied()
    if denied:
        return denied
    try:
        y, m = (int(x) for x in str(args.get("month") or date.today().strftime("%Y-%m")).split("-")[:2])
        start = date(y, m, 1)
    except ValueError:
        return res("Month must be YYYY-MM", {}, 400)
    end = (start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    emps = _people(args)
    days = _Days(emps, start, end)
    one = emps[0] if args.get("employee_id") and emps else None
    by_day = {}
    for ev in _events(emps, args, start, end):
        by_day.setdefault(ev["date"], []).append(ev)
    warn, wait = {}, {}
    for (_, d), a in days.att.items():
        if a.site_warning == "Open":
            warn[d] = warn.get(d, 0) + 1
    for _, d in days.pending:
        wait[d] = wait.get(d, 0) + 1
    out, d = [], start
    while d <= end:
        n = dict.fromkeys((*COUNTS, "unmarked"), 0)
        for e in emps:
            st = days.state(e, d)
            if st:
                n[st] += 1
        row = {"date": str(d), "day_type": days.type(d), "holiday": days.holidays[d].name if d in days.holidays else None,
               **n, "warnings": warn.get(d, 0), "pending_leave": wait.get(d, 0), "events": by_day.get(str(d), [])}
        if one:
            row["mine"] = _person(one, d, days, {})
        out.append(row)
        d += timedelta(days=1)
    return res("ok", {"month": start.strftime("%Y-%m"), "today": str(days.today), "people": len(emps), "days": out})


def _person(e, d, days, sites):
    a, lv, ask = days.att.get((e.id, d)), days.leave.get((e.id, d)), days.pending.get((e.id, d))
    return {
        **emp_brief(e), "state": days.state(e, d),
        "check_in": a.check_in_at.isoformat() if a and a.check_in_at else None,
        "check_out": a.check_out_at.isoformat() if a and a.check_out_at else None,
        "hours": float(a.work_hours) if a and a.work_hours is not None else None,
        "late": a.late_minutes if a else None, "early": a.early_minutes if a else None,
        "place": (sites.get(a.check_in_site_id) or a.check_in_place or ("Entered by HR" if a.source == "HR" else None)) if a else None,
        "selfie": https_url(a.check_in_selfie) if a else None,
        "warning": bool(a and a.site_warning == "Open"), "remarks": a.remarks if a else None,
        "leave": lv.leave_type.name if lv and lv.leave_type else None, "half_day": lv.half_day if lv else None,
        "pending_leave": (ask.leave_type.name if ask.leave_type else "Leave") if ask else None,
    }


def day(args):
    denied = _denied()
    if denied:
        return denied
    d = to_date(args.get("date"))
    if not d:
        return res("Date is required", {}, 400)
    emps = _people(args)
    days = _Days(emps, d, d)
    sites = {x.id: x.name for x in HrAttendanceSite.query.all()}
    return res("ok", {
        "date": str(d), "day_type": days.type(d), "holiday": days.holidays[d].name if d in days.holidays else None,
        "people": [_person(e, d, days, sites) for e in emps], "events": _events(emps, args, d, d),
    })

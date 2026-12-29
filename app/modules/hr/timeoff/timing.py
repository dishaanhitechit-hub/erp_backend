"""Office timing in attendance: lunch taken off the hours, late and early marks, Absent for a very short day.

Office start, end and lunch are the company's one timing (app/modules/mis/task/workhours.py), used by the
task clock as well. HR sets it on Leave › Settings, with the date attendance follows it from
(attendance.timing_from). Days before that date, and every day while it is empty, keep the plain rule:
hours = out - in, Half Day under the full day hours.
"""
from datetime import datetime

from app.models.hr_time import HrLeaveRequest

from .common import to_date


def office():
    from app.modules.mis.task import workhours as wh
    st = wh.get_settings()
    return {k: st[k] for k in wh.OFFICE_KEYS}


def follows(settings, d):
    """Does attendance of this date follow the office timing?"""
    start = to_date(settings["attendance"].get("timing_from"))
    return bool(start and d >= start)


def _at(d, hhmm):
    return datetime.combine(d, datetime.strptime(hhmm, "%H:%M").time())


def _minutes(start, end):
    return max(int((end - start).total_seconds() // 60), 0)


def office_minutes(o=None):
    """Minutes of work in a full office day, lunch taken off."""
    o = o or office()
    d = datetime(2000, 1, 1).date()
    lunch = _minutes(_at(d, o["breakStart"]), _at(d, o["breakEnd"])) if o.get("breakStart") else 0
    return _minutes(_at(d, o["start"]), _at(d, o["end"])) - lunch


def _leave(a):
    """'full', 'First half', 'Second half' or None: approved leave on that day."""
    r = HrLeaveRequest.query.filter(
        HrLeaveRequest.employee_id == a.employee_id, HrLeaveRequest.status == "Approved",
        HrLeaveRequest.from_date <= a.att_date, HrLeaveRequest.to_date >= a.att_date).first()
    return (r.half_day or "full") if r else None


def clear(a):
    a.late_minutes = a.early_minutes = a.lunch_minutes = None


def mark(a, settings):
    """Set the late, early and lunch minutes from the times of the day, and return
    (on time at both ends, leave of the day). A half on leave is neither late nor early."""
    clear(a)
    if not follows(settings, a.att_date) or not a.check_in_at:
        return False, None
    o, grace = office(), int(settings["attendance"].get("grace_minutes") or 0)
    if a.check_out_at and a.check_out_at > a.check_in_at:
        a.lunch_minutes = 0
        if o.get("breakStart"):
            a.lunch_minutes = _minutes(max(a.check_in_at, _at(a.att_date, o["breakStart"])),
                                       min(a.check_out_at, _at(a.att_date, o["breakEnd"])))
    if a.day_type != "Working":
        return False, None
    late = _minutes(_at(a.att_date, o["start"]), a.check_in_at)
    early = _minutes(a.check_out_at, _at(a.att_date, o["end"])) if a.check_out_at else None
    late, early = (x if x is None or x > grace else 0 for x in (late, early))
    leave = _leave(a)
    a.late_minutes = 0 if leave in ("full", "First half") else late
    a.early_minutes = 0 if early is not None and leave in ("full", "Second half") else early
    return late == 0 and early == 0, leave


def words(minutes):
    h, m = divmod(int(minutes), 60)
    return " ".join(x for x in (f"{h} h" if h else "", f"{m} min" if m else "") if x)

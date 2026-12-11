"""
MIS Self Task — per-task scores shown on the Task page.

  Effort Score (0–100)       once Done: work time against the estimate (same rule
                             as the grade card's "Time vs estimate"): worked ÷
                             estimate ≤ 1.10 → 100, ≥ 2.0 → 0, straight line
                             between. Needs an estimate.
  Result Score (0–100)       only once the task is Done: 100, minus 30 if it was
                             finished after its deadline, minus 20 for each reopen
                             (rework). Never below 0.
  Productive Hour Ratio (%)  clock time (Start → Pause / Done) ÷ working hours that
                             passed between the first Start and Done (or now).
                             Working hours follow HR → Time settings: weekly-off
                             days and the holiday list are skipped, each working
                             day counts inside 09:30–18:30, at most the HR
                             full-day hours (default 8).

Team tasks have no task clock, so they get a Result Score only.
Keep the numbers in step with GRADECARD.md (section "Task page scores").
"""
from datetime import datetime, timedelta, time, timezone

from app.models.misTask import APP_TZ

TIME_GRACE, TIME_ZERO = 1.10, 2.0
LATE_PENALTY, REOPEN_PENALTY = 30, 20
OFFICE_START, OFFICE_END = time(9, 30), time(18, 30)


class WorkCalendar:
    """HR's weekly offs, holidays and full-day hours — read once per request."""

    def __init__(self):
        self.week_off, self.day_cap, self._hol = {6}, 8 * 3600, None
        try:
            from app.modules.hr.timeoff.common import get_settings
            st = get_settings()
            self.week_off = set(st.get("week_off_days") or [6])
            self.day_cap = int(float((st.get("attendance") or {}).get("full_day_hours") or 8) * 3600)
        except Exception:          # HR settings unreadable → Mon–Sat, 8 h
            pass

    def is_working(self, d):
        if self._hol is None:
            try:
                from app.models.hr_time import HrHoliday
                self._hol = {h.holiday_date for h in HrHoliday.query.with_entities(HrHoliday.holiday_date).all()}
            except Exception:
                self._hol = set()
        return d.weekday() not in self.week_off and d not in self._hol


def _local(dt_utc):
    return dt_utc.replace(tzinfo=timezone.utc).astimezone(APP_TZ)


def office_seconds(start_utc, end_utc, cal=None):
    """Seconds of working time between two naive-UTC datetimes."""
    if not start_utc or not end_utc or end_utc <= start_utc:
        return 0
    cal = cal or WorkCalendar()
    s, e = _local(start_utc), _local(end_utc)
    total, day = 0, s.date()
    while day <= e.date():
        if cal.is_working(day):
            o = datetime.combine(day, OFFICE_START, tzinfo=APP_TZ)
            c = datetime.combine(day, OFFICE_END, tzinfo=APP_TZ)
            lo, hi = max(o, s), min(c, e)
            if hi > lo:
                total += min(cal.day_cap, (hi - lo).total_seconds())
        day += timedelta(days=1)
    return int(total)


def effort_score(worked_s, estimated_h):
    if not estimated_h or not worked_s:
        return None
    ratio = worked_s / (float(estimated_h) * 3600)
    if ratio <= TIME_GRACE:
        return 100.0
    if ratio >= TIME_ZERO:
        return 0.0
    return round(100.0 * (TIME_ZERO - ratio) / (TIME_ZERO - TIME_GRACE), 1)


def result_score(task):
    if task.status != "Done" or not task.completed_at:
        return None
    score = 100
    due = task.due_at
    if due and task.completed_at > due:
        score -= LATE_PENALTY
    score -= REOPEN_PENALTY * (task.reopen_count or 0)
    return float(max(0, score))


def productive_parts(task, now=None, cal=None):
    """(worked seconds, office seconds) — the two sides of the ratio, or None."""
    if task.is_team or not task.started_at or task.status == "Cancelled":
        return None
    now = now or datetime.utcnow()
    end = task.completed_at if task.status == "Done" and task.completed_at else now
    worked = task.live_worked_seconds(now)
    span = office_seconds(task.started_at, end, cal)
    if span <= 0:
        return None
    return worked, span


def task_scores(task, now=None, cal=None):
    now = now or datetime.utcnow()
    parts = productive_parts(task, now, cal)
    done = task.status == "Done"
    return {
        "effortScore": effort_score(task.worked_seconds, task.estimated_hours) if done and not task.is_team else None,
        "resultScore": result_score(task),
        "productiveRatio": round(min(100.0, 100.0 * parts[0] / parts[1]), 1) if parts else None,
    }


def summary(tasks, now=None):
    """Averages over a set of tasks (the page KPIs). Ratio is hours-weighted."""
    now, cal = now or datetime.utcnow(), WorkCalendar()
    eff, res, worked, span = [], [], 0, 0
    for t in tasks:
        s = task_scores(t, now, cal)
        if s["effortScore"] is not None:
            eff.append(s["effortScore"])
        if s["resultScore"] is not None:
            res.append(s["resultScore"])
        p = productive_parts(t, now, cal)
        if p:
            worked += min(p[0], p[1])
            span += p[1]
    avg = lambda xs: round(sum(xs) / len(xs), 1) if xs else None
    return {
        "effortScore": avg(eff), "effortCount": len(eff),
        "resultScore": avg(res), "resultCount": len(res),
        "productiveRatio": round(100.0 * worked / span, 1) if span else None,
        "productiveHours": round(worked / 3600, 1),
        "officeHours": round(span / 3600, 1),
    }

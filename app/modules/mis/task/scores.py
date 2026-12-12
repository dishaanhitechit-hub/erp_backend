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
                             Working hours = the company schedule set on the Task
                             Dashboard (office start–end less the break); HR
                             weekly offs and holidays are skipped.
  Overtime                   after-hours clock time the person chose to work
                             (shown apart, never in the scores).

Team tasks have no task clock, so they get a Result Score only.
Keep the numbers in step with GRADECARD.md (section "Task page scores").
"""
from datetime import datetime

# Working hours (company schedule + HR weekly offs / holidays) live in workhours.py.
from app.modules.mis.task.workhours import WorkCalendar, calendar, office_seconds  # noqa: F401  (re-exported)

TIME_GRACE, TIME_ZERO = 1.10, 2.0
LATE_PENALTY, REOPEN_PENALTY = 30, 20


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
    worked = task.live_worked_seconds(now, cal)
    span = office_seconds(task.started_at, end, cal)
    if span <= 0:
        return None
    return worked, span


def task_scores(task, now=None, cal=None):
    now, cal = now or datetime.utcnow(), cal or calendar()
    parts = productive_parts(task, now, cal)
    done = task.status == "Done"
    return {
        "effortScore": effort_score(task.worked_seconds, task.estimated_hours) if done and not task.is_team else None,
        "resultScore": result_score(task),
        "productiveRatio": round(min(100.0, 100.0 * parts[0] / parts[1]), 1) if parts else None,
    }


def summary(tasks, now=None):
    """Averages over a set of tasks (the page KPIs). Ratio is hours-weighted."""
    now, cal = now or datetime.utcnow(), calendar()
    eff, res, worked, span, overtime = [], [], 0, 0, 0
    for t in tasks:
        s = task_scores(t, now, cal)
        if s["effortScore"] is not None:
            eff.append(s["effortScore"])
        if s["resultScore"] is not None:
            res.append(s["resultScore"])
        overtime += t.live_overtime_seconds(now, cal)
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
        "overtimeHours": round(overtime / 3600, 1),
    }

"""
MIS task clock — company working hours.

One company schedule, stored in app_setting under KEY. The office timing is set by HR on
Leave › Settings, because attendance follows it too (hr/timeoff/timing.py):

    start / end            office hours, local time ("09:30" / "18:30")
    breakStart / breakEnd  optional lunch break inside them (not counted)

The rest is set on the Task Dashboard by holders of `mis_task_dashboard.EDIT` (or super admin):

    reminderMinutes        how long before `end` a running task asks "start overtime?"
    overtimeMaxHours       an overtime run stops by itself after this many after-hours hours

Weekly offs and holidays still come from HR → Time settings / holiday list.

The task clock counts only working time. Time outside working hours (before start, after end,
weekly offs, holidays) counts as OVERTIME, but only when the person chose overtime for that run;
otherwise it is not counted and the task is paused at the end of the day (see auto_tick).
The break counts as neither.
"""
from datetime import datetime, timedelta, time, timezone

from flask import g, has_app_context

from app.extensions import db
from app.models.misTask import APP_TZ

KEY = "mis.work_hours"
DASH_PERM = "mis_task_dashboard"     # VIEW = all-task dashboard, EDIT = also set the overtime rules
OFFICE_KEYS = ("start", "end", "breakStart", "breakEnd")     # set by HR only

DEFAULTS = {
    "start": "09:30", "end": "18:30",
    "breakStart": "13:30", "breakEnd": "14:30",
    "reminderMinutes": 15,
    "overtimeMaxHours": 4,
}


class HoursError(Exception):
    def __init__(self, msg, code=400):
        super().__init__(msg)
        self.msg, self.code = msg, code


def _hm(v):
    return datetime.strptime(str(v), "%H:%M").time()


def _clean(raw):
    """Validated settings dict (raises HoursError)."""
    out = dict(DEFAULTS)
    out.update({k: v for k, v in (raw or {}).items() if k in DEFAULTS})
    try:
        s, e = _hm(out["start"]), _hm(out["end"])
    except (TypeError, ValueError):
        raise HoursError("Office start and end must be times like 09:30")
    if e <= s:
        raise HoursError("Office end must be after office start")
    bs, be = out.get("breakStart") or None, out.get("breakEnd") or None
    if bool(bs) != bool(be):
        raise HoursError("Give both break start and break end, or leave both empty")
    if bs:
        try:
            bs_t, be_t = _hm(bs), _hm(be)
        except (TypeError, ValueError):
            raise HoursError("Break start and end must be times like 13:30")
        if not (s <= bs_t < be_t <= e):
            raise HoursError("The break must sit inside office hours")
    out["breakStart"], out["breakEnd"] = bs, be
    try:
        out["reminderMinutes"] = int(out["reminderMinutes"])
        out["overtimeMaxHours"] = float(out["overtimeMaxHours"])
    except (TypeError, ValueError):
        raise HoursError("Reminder minutes and overtime hours must be numbers")
    if not 0 <= out["reminderMinutes"] <= 120:
        raise HoursError("Reminder must be 0–120 minutes before office end")
    if not 0.5 <= out["overtimeMaxHours"] <= 16:
        raise HoursError("Overtime limit must be 0.5–16 hours")
    return out


def get_settings():
    """Current schedule (defaults when never saved). Cached for the request."""
    if has_app_context() and "_mis_work_hours" in g:
        return g._mis_work_hours
    from app.models.issueTracker import AppSetting
    try:
        row = db.session.get(AppSetting, KEY)
        st = _clean(row.value if row else None)
    except HoursError:
        st = dict(DEFAULTS)
    except Exception:
        db.session.rollback()
        st = dict(DEFAULTS)
    if has_app_context():
        g._mis_work_hours = st
    return st


def save_settings(data, user_id, commit=True):
    """Change the given keys; the others stay as they are."""
    from app.models.issueTracker import AppSetting
    st = _clean({**get_settings(), **(data or {})})
    row = db.session.get(AppSetting, KEY)
    if row is None:
        row = AppSetting(key=KEY)
        db.session.add(row)
    row.value, row.updated_by = st, user_id
    if commit:
        db.session.commit()
    else:
        db.session.flush()
    if has_app_context():
        g.pop("_mis_work_hours", None)
        g.pop("_mis_work_cal", None)
    return st


def can_manage(user_id):
    """Super admin, or mis_task_dashboard.EDIT in any project."""
    from app.modules.mis.common import has_perm, is_super, member_project_ids
    return is_super(user_id) or any(has_perm(user_id, pid, DASH_PERM, "EDIT") for pid in member_project_ids(user_id))


def can_view_dashboard(user_id):
    from app.modules.mis.common import has_perm, is_super, member_project_ids
    return is_super(user_id) or any(has_perm(user_id, pid, DASH_PERM, "VIEW") for pid in member_project_ids(user_id))


# ─────────────────────────────── calendar ──────────────────────────────

class WorkCalendar:
    """Office hours + HR weekly offs + holidays — read once per request (see calendar())."""

    def __init__(self, settings=None):
        st = settings or get_settings()
        self.settings = st
        self.start, self.end = _hm(st["start"]), _hm(st["end"])
        self.brk = (_hm(st["breakStart"]), _hm(st["breakEnd"])) if st.get("breakStart") else None
        self.week_off, self._hol = {6}, None
        try:
            from app.modules.hr.timeoff.common import get_settings as hr_settings
            self.week_off = set(hr_settings().get("week_off_days") or [6])
        except Exception:          # HR settings unreadable → Mon–Sat
            pass

    def is_working(self, d):
        if self._hol is None:
            try:
                from app.models.hr_time import HrHoliday
                self._hol = {h.holiday_date: h.name for h in
                             HrHoliday.query.with_entities(HrHoliday.holiday_date, HrHoliday.name).all()}
            except Exception:
                self._hol = {}
        return d.weekday() not in self.week_off and d not in self._hol

    def _at(self, d, t):
        return datetime.combine(d, t, tzinfo=APP_TZ)

    def window(self, d):
        """(open, close, break) for a working day as local datetimes; None on a day off."""
        if not self.is_working(d):
            return None
        brk = (self._at(d, self.brk[0]), self._at(d, self.brk[1])) if self.brk else None
        return self._at(d, self.start), self._at(d, self.end), brk

    def state(self, now_utc=None):
        """'office' | 'break' | 'after' (outside working hours, incl. days off) at that moment."""
        now = _local(now_utc or datetime.utcnow())
        w = self.window(now.date())
        if not w or not (w[0] <= now < w[1]):
            return "after"
        if w[2] and w[2][0] <= now < w[2][1]:
            return "break"
        return "office"

    def closed_reason(self, now_utc=None):
        """Why it is not office time at that moment, in words (when state() is 'after')."""
        now = _local(now_utc or datetime.utcnow())
        d = now.date()
        if not self.is_working(d):
            if d in self._hol:
                return f"Today is a holiday ({self._hol[d]})."
            return f"{d:%A} is a weekly off."
        if now.time() < self.start:
            return f"Office hours start at {self.start:%I:%M %p}."
        return f"Office hours ended at {self.end:%I:%M %p}."

    def end_today_utc(self, now_utc=None):
        """Today's office end (naive UTC), or None on a day off."""
        w = self.window(_local(now_utc or datetime.utcnow()).date())
        return w[1].astimezone(timezone.utc).replace(tzinfo=None) if w else None


def calendar():
    """The request's WorkCalendar (fresh one outside a request)."""
    if not has_app_context():
        return WorkCalendar()
    cal = g.get("_mis_work_cal")
    if cal is None:
        cal = g._mis_work_cal = WorkCalendar()
    return cal


def _local(dt_utc):
    return dt_utc.replace(tzinfo=timezone.utc).astimezone(APP_TZ)


def _overlap(a, b, lo, hi):
    lo, hi = max(a, lo), min(b, hi)
    return max(0.0, (hi - lo).total_seconds())


def split_seconds(start_utc, end_utc, cal=None):
    """(office, after_hours) seconds between two naive-UTC datetimes. The break is neither."""
    if not start_utc or not end_utc or end_utc <= start_utc:
        return 0, 0
    cal = cal or calendar()
    s, e = _local(start_utc), _local(end_utc)
    office = after = 0.0
    day = s.date()
    while day <= e.date():
        d0 = datetime.combine(day, time(0), tzinfo=APP_TZ)
        d1 = d0 + timedelta(days=1)
        lo, hi = max(s, d0), min(e, d1)
        if hi > lo:
            w = cal.window(day)
            if not w:
                after += (hi - lo).total_seconds()
            else:
                in_window = _overlap(lo, hi, w[0], w[1])
                brk = _overlap(lo, hi, w[2][0], w[2][1]) if w[2] else 0.0
                office += in_window - brk
                after += (hi - lo).total_seconds() - in_window
        day += timedelta(days=1)
    return int(office), int(after)


def office_seconds(start_utc, end_utc, cal=None):
    return split_seconds(start_utc, end_utc, cal)[0]

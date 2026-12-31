"""
Dates and times: the rules
--------------------------
* A plain day (bill date, entry date) is what the user typed. It is never converted.
* datetime.utcnow() columns (created_at, submitted_at, final_approved_at ...) hold UTC, without a zone.
* server_default=now() columns hold India time, because Postgres writes them (app/config.py fixes its clock).
  Declare a new one as DbLocalDateTime, so Python always gets UTC; or send it with created_ts_db().
* API answers: a time without a zone is UTC. The web app (src/lib/serverTime.js) and the phone app
  convert it to India time. Send a time that is already India time with its zone.
* Text made here (PDF, WhatsApp, e-mail): ist_text(). Never strftime a UTC time for people to read.
"""
from datetime import datetime, date, time, timedelta, timezone
import calendar

from sqlalchemy.types import DateTime, TypeDecorator

IST = timezone(timedelta(hours=5, minutes=30), "IST")      # India has no summer time


def to_ist(dt):
    """A stored UTC time (or one with a zone) as India time."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST)


def ist_text(dt, fmt="%d-%b-%Y; %H:%M") -> str:
    """A stored UTC time as text in India time, "" when there is none."""
    return to_ist(dt).strftime(fmt) if dt else ""


class DbLocalDateTime(TypeDecorator):
    """Column filled by Postgres now(), which writes India time without a zone. Python reads and
    compares it as UTC, like every other time. Nothing changes in the database."""
    impl = DateTime
    cache_ok = True
    _OFFSET = IST.utcoffset(None)

    def process_bind_param(self, value, dialect):
        if value is None or dialect.name != "postgresql":
            return value
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value + self._OFFSET

    def process_result_value(self, value, dialect):
        if value is None or dialect.name != "postgresql":
            return value
        return value - self._OFFSET


def parse_date(value, field_name="date"):
    """Parse and validate a date value before writing to the DB.

    Rules:
      - None / empty string → returns None (safe for optional fields)
      - date/datetime object → validates year is 4 digits, returns as-is
      - string → must match YYYY-MM-DD strictly with a 4-digit year and be
        a real calendar date (e.g. 2024-02-30 is rejected)

    Raises ValueError with a clear message so callers can return a 400
    before any corrupt value reaches the database.
    """
    if value is None or value == "":
        return None

    if isinstance(value, (date, datetime)):
        if not (1000 <= value.year <= 9999):
            raise ValueError(
                f"{field_name}: year must be 4 digits (got {value.year})"
            )
        return value

    raw = str(value).strip()
    # Enforce strict YYYY-MM-DD format — rejects partial strings like "62026-1-1"
    import re as _re
    if not _re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        raise ValueError(
            f"{field_name}: '{raw}' is not a valid date — expected YYYY-MM-DD"
        )
    try:
        parsed = datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError(
            f"{field_name}: '{raw}' is not a real calendar date (e.g. month/day out of range)"
        )
    if parsed.year < 1000:
        raise ValueError(
            f"{field_name}: year must be 4 digits (got {parsed.year})"
        )
    return parsed


EARLIEST_DOC_YEAR = 2015
MAX_DAYS_AHEAD = 366


def today_ist():
    """Today in India, whatever the server's clock is set to."""
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("Asia/Kolkata")).date()


def parse_entry_date(value, field_name="Date"):
    """Date of an accounts / stock document: a real date from 2015 up to a year
    ahead. A year typed as 0026 would fall outside every date filter."""
    d = parse_date(value, field_name)
    if d is None:
        return None
    if isinstance(d, datetime):
        d = d.date()
    if d.year < EARLIEST_DOC_YEAR or (d - today_ist()).days > MAX_DAYS_AHEAD:
        raise ValueError(f"{field_name} {d.strftime('%d-%m-%Y')} is not possible — check the year")
    return d


def parse_datetime(value, field_name="datetime"):
    """Parse a date/datetime string from the frontend into a datetime object.

    Accepts: None/empty → None; datetime object → as-is; strings in any of
    these formats: YYYY-MM-DD HH:MM:SS, YYYY-MM-DD HH:MM, YYYY-MM-DDTHH:MM:SS,
    YYYY-MM-DDTHH:MM, YYYY-MM-DD (treated as midnight).
    Raises ValueError with a clear message on unrecognised input.
    """
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    raw = str(value).strip()
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M",
        "%Y-%m-%d",
    ):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    raise ValueError(
        f"{field_name}: '{raw}' is not a recognised datetime — "
        "expected YYYY-MM-DD or YYYY-MM-DD HH:MM"
    )


def parse_time(value, field_name="time"):
    """Parse and validate a time value before writing to the DB.

    Accepts: None/empty → None; time object → as-is; strings HH:MM or HH:MM:SS.
    Raises ValueError with a clear message on invalid input.
    """
    if value is None or value == "":
        return None

    if isinstance(value, time):
        return value

    import re as _re
    raw = str(value).strip()
    if not _re.fullmatch(r"\d{2}:\d{2}(:\d{2})?", raw):
        raise ValueError(
            f"{field_name}: '{raw}' is not a valid time — expected HH:MM or HH:MM:SS"
        )
    fmt = "%H:%M:%S" if len(raw) == 8 else "%H:%M"
    try:
        return datetime.strptime(raw, fmt).time()
    except ValueError:
        raise ValueError(
            f"{field_name}: '{raw}' is not a valid time (hours 0-23, minutes 0-59)"
        )


def fmt_time(dt) -> str | None:
    """A stored time for an API answer (UTC, the apps convert it)."""
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else None


def fmt_date(d) -> str | None:
    """Format a date or datetime to YYYY-MM-DD string for API responses.

    Returns None for None input. Always strips time so the result is safe
    for <input type="date"> on the frontend.
    """
    if d is None:
        return None
    return d.strftime("%Y-%m-%d")


def last_month_range() -> tuple[datetime, datetime]:
    """Return (start, end) datetime for the previous calendar month (UTC-midnight boundaries)."""
    today = date.today()
    first_this_month = today.replace(day=1)
    last_day_prev    = first_this_month.replace(day=1) - __import__("datetime").timedelta(days=1)
    first_day_prev   = last_day_prev.replace(day=1)

    start = datetime(first_day_prev.year, first_day_prev.month, 1, 0, 0, 0)
    end   = datetime(
        last_day_prev.year,
        last_day_prev.month,
        calendar.monthrange(last_day_prev.year, last_day_prev.month)[1],
        23, 59, 59,
    )
    return start, end


def month_label(start: datetime) -> str:
    return start.strftime("%B %Y")


def period_label(start: datetime, end: datetime) -> str:
    return f"{start.strftime('%d %b %Y')} – {end.strftime('%d %b %Y')}"


def created_ts(dt) -> str | None:
    """DB entry time for list rows ("Created On" column), as ISO-8601 UTC.

    ``created_at`` columns hold naive UTC (datetime.utcnow / now() on a UTC
    server); the trailing Z lets the browser show it in the viewer's time.
    """
    if dt is None:
        return None
    if getattr(dt, "tzinfo", None) is not None:
        from datetime import timezone
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _db_utc_offset():
    """DB session's UTC offset (timedelta), read once per request."""
    from datetime import timedelta
    from flask import g, has_request_context
    from sqlalchemy import text
    from app.extensions import db

    if has_request_context() and "_db_utc_offset" in g:
        return g._db_utc_offset
    secs = db.session.execute(text("SELECT EXTRACT(TIMEZONE FROM now())")).scalar() or 0
    offset = timedelta(seconds=float(secs))
    if has_request_context():
        g._db_utc_offset = offset
    return offset


def created_ts_db(dt) -> str | None:
    """created_ts() for columns filled by Postgres now() (server_default),
    which hold the DB session's local time rather than UTC."""
    if dt is None:
        return None
    return created_ts(dt - _db_utc_offset())

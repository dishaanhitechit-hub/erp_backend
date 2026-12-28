"""Running-time order of the log entries (log sheets) of one Machinery Log Book.

The rule: a log book is written forward only. Date and time are read together
as one point in time, and a new entry may start only when the last entry of
that log book has finished:

    last entry   26 Dec 2026, 08:00 PM -> 10:00 PM
    next entry   26 Dec 2026, 10:00 PM or anything later; never before

  * A finish time earlier than the start time means the machine ran past
    midnight: the entry finishes on the next day.
  * Every entry counts from the moment it is saved, drafts included. Rejected
    entries do not count, so the time they covered can be entered again.
  * An entry sent back for correction may already have newer entries after it.
    It stays in its own place: between the entry before it and the one after it
    (or it is moved behind the last entry).

A log book belongs to one project, so the order is per project as well.
"""

from datetime import datetime, time, timedelta

from app.extensions import db
from app.models.machineryLogBook import LogBookEntry, MachineryLogBook

_NOT_COUNTED = ("Rejected", "Cancelled", "Deleted")


# ══════════════════════════════════════════════════════════════════
# ONE ENTRY'S PERIOD
# ══════════════════════════════════════════════════════════════════

def period_of(row):
    """(start, finish) of a saved entry, or None without a running date.

    Older entries may miss a time: no start = start of the day, no finish = the start.
    """
    if not row.running_date:
        return None
    start = datetime.combine(row.running_date, row.running_start_time or time.min)
    if not row.running_finish_time:
        return start, start
    finish = datetime.combine(row.running_date, row.running_finish_time)
    return start, finish + timedelta(days=1) if finish < start else finish


def running_minutes(row):
    """Minutes the machine ran, or None while a time is missing."""
    if not (row.running_date and row.running_start_time and row.running_finish_time):
        return None
    start, finish = period_of(row)
    return int((finish - start).total_seconds() // 60)


def fmt_at(dt):
    """For the API: local date + time, no zone (as typed on the log sheet).

    Do not name such a field "...At": the mobile app reads those as UTC and shifts them.
    """
    return dt.strftime("%Y-%m-%dT%H:%M") if dt else None


def _say(dt):
    return dt.strftime("%d %b %Y, %I:%M %p")


# ══════════════════════════════════════════════════════════════════
# ENTRIES OF A LOG BOOK
# ══════════════════════════════════════════════════════════════════

_COLUMNS = (
    LogBookEntry.id, LogBookEntry.log_uid, LogBookEntry.log_book_id,
    LogBookEntry.running_date, LogBookEntry.running_start_time, LogBookEntry.running_finish_time,
    LogBookEntry.operator_name, LogBookEntry.workflow_status, LogBookEntry.status,
)


def _counts(row):
    return (row.workflow_status or "") not in _NOT_COUNTED and (row.status or "Active") == "Active"


def _periods(log_book_id, exclude_id=None):
    """[(start, finish, row)] of the entries that count, without `exclude_id`."""
    rows = db.session.query(*_COLUMNS).filter(LogBookEntry.log_book_id == log_book_id).all()
    return [(*period_of(r), r) for r in rows if r.id != exclude_id and _counts(r) and period_of(r)]


def _last(periods):
    return max(periods, key=lambda p: (p[1], p[0], p[2].id), default=None)


def _slot(periods, entry):
    """(not_before, not_after): the place `entry` has now among the other entries."""
    own = period_of(entry)
    if not own:
        return None, None
    here = (own[0], entry.id)
    before = [p[1] for p in periods if (p[0], p[2].id) < here]
    after = [p[0] for p in periods if (p[0], p[2].id) > here]
    return max(before, default=None), min(after, default=None)


def _last_entry_json(last):
    if not last:
        return None
    start, finish, row = last
    return {
        "entryId":        row.id,
        "logUid":         row.log_uid,
        "from":           fmt_at(start),
        "till":           fmt_at(finish),
        "operatorName":   row.operator_name,
        "workflowStatus": row.workflow_status,
    }


def entry_window(log_book_id, entry=None):
    """What the entry form shows: the last entry and from when the next may start.

    `entry`: the entry being edited. It is left out of the search, and when newer
    entries follow it, `slot` is the time it may be corrected within.
    """
    periods = _periods(log_book_id, entry.id if entry else None)
    last = _last(periods)
    not_before, not_after = _slot(periods, entry) if entry else (None, None)
    return {
        "lastEntry":     _last_entry_json(last),
        "nextStartFrom": fmt_at(last[1]) if last else None,
        "slot": {"notBefore": fmt_at(not_before), "notAfter": fmt_at(not_after)} if not_after else None,
    }


def book_summaries(project_code):
    """{log_book_id: {"entryCount", "lastEntryTill"}} for the log book list, in one query."""
    rows = db.session.query(*_COLUMNS).join(
        MachineryLogBook, MachineryLogBook.id == LogBookEntry.log_book_id
    ).filter(MachineryLogBook.project_code == project_code).all()
    counts, periods = {}, {}
    for r in rows:
        counts[r.log_book_id] = counts.get(r.log_book_id, 0) + 1
        if _counts(r) and period_of(r):
            periods.setdefault(r.log_book_id, []).append((*period_of(r), r))
    last = {book: _last(p) for book, p in periods.items()}
    return {book: {"entryCount": n, "lastEntryTill": fmt_at(last[book][1]) if book in last else None}
            for book, n in counts.items()}


# ══════════════════════════════════════════════════════════════════
# THE CHECK (create / edit / submit)
# ══════════════════════════════════════════════════════════════════

def lock_log_book(log_book_id):
    """The log book, locked until commit: two people saving an entry at the same
    moment are checked one after the other, not both against the same last entry."""
    return (MachineryLogBook.query.filter_by(id=log_book_id)
            .populate_existing().with_for_update().first())


def check_order(log_book, running_date, start_time, finish_time, entry=None):
    """Raise ValueError when an entry with these times may not be saved in `log_book`.

    `entry`: the saved entry, when it is already in this log book. Call it before
    the new times are put on the entry, since its present place is read from it.
    """
    missing = [label for label, value in (("Running Date", running_date),
                                          ("Running Start Time", start_time),
                                          ("Running Finish Time", finish_time)) if not value]
    if missing:
        raise ValueError(f"{', '.join(missing)} required")
    if start_time == finish_time:
        raise ValueError("Running Finish Time must be after Running Start Time")

    start = datetime.combine(running_date, start_time)
    finish = datetime.combine(running_date, finish_time)
    if finish < start:
        finish += timedelta(days=1)

    periods = _periods(log_book.id, entry.id if entry else None)
    last = _last(periods)
    if not last or start >= last[1]:
        return

    if entry:
        not_before, not_after = _slot(periods, entry)
        if not_after:
            if (not not_before or start >= not_before) and finish <= not_after:
                return
            after = f"start from {_say(not_before)} and " if not_before else ""
            raise ValueError(
                f"Log Book {log_book.log_book_no} already has entries after this one: "
                f"it must {after}finish by {_say(not_after)}"
            )

    raise ValueError(
        f"Last entry of Log Book {log_book.log_book_no} (Log UID {last[2].log_uid}) finished on "
        f"{_say(last[1])}. A new entry can only start from then"
    )

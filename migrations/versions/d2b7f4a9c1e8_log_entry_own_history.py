"""log entries keep their own approval history, apart from log books

Log books and log book entries both wrote approval_history under 'log_sheet' with
only their record id, so log book 5 and log entry 5 showed each other's history.
Log entries now use 'log_entry'; log books stay on 'log_sheet'. Both still use the
Log Sheet approval path (workflow alias log_entry -> log_sheet).

Old rows are sorted by what the records themselves say:
  * the record exists in the row's project and was created before the row
  * its submitted / approved / rejected time and user match the row
  * the step was possible then (only a submitted record can be approved, ...)
A row that still fits both is never guessed: it is kept under 'log_sheet_unsorted',
shown on neither record. Nothing is deleted; downgrade puts every row back.

Revision ID: d2b7f4a9c1e8
Revises: c4e8a1f7d3b6
Create Date: 2026-12-28
"""
from collections import Counter
from datetime import timedelta

from alembic import op
import sqlalchemy as sa

revision = "d2b7f4a9c1e8"
down_revision = "c4e8a1f7d3b6"
branch_labels = None
depends_on = None

BOOK, ENTRY, UNSORTED = "log_sheet", "log_entry", "log_sheet_unsorted"
_NEAR = timedelta(seconds=5)       # the record is stamped and the row written in one transaction

# action -> (time, user) the record keeps of its latest such step
_STAMPS = {"SUBMIT": ("submitted_at", "submitted_by"),
           "FINAL_APPROVE": ("final_approved_at", "approved_by"),
           "REJECT": ("rejected_at", "rejected_by")}


# ── which steps a record can take ────────────────────────────────────────────
# state: ("Draft"|"Reback"|"Approved"|"Rejected", 0) or ("Pending", lowest level it can be on)

def _next(state, row):
    """State after `row`, or None when the record could not have taken that step."""
    name, at = state
    action, level = row["action"], row["level_no"] or 0
    if action == "SUBMIT":
        if name not in ("Draft", "Reback"):
            return None
        return ("Pending", level) if level else ("Approved", 0)     # 0: the project has no approver
    if action == "REBACK" and name == "Approved":                   # sent back after approval
        return ("Reback", 0)
    if action in ("APPROVE", "FINAL_APPROVE", "REJECT", "REBACK"):
        if name != "Pending" or level < at:                         # levels can only be skipped upwards
            return None
        return {"APPROVE": ("Pending", level + 1), "FINAL_APPROVE": ("Approved", 0),
                "REJECT": ("Rejected", 0), "REBACK": ("Reback", 0)}[action]
    return state if name == "Approved" else None                    # REBACK_REQUEST...: approved records only


def _ends_ok(state, record):
    name, at = state
    status = record["workflow_status"] or "Draft"
    if status.startswith("Pending"):
        return name == "Pending" and (record["current_level"] or 0) >= at
    if status == "Approved" and name == "Pending":
        return record["final_approved_at"] is None                  # approver removed in Settings: no row
    return name == status


# ── whose row is it ──────────────────────────────────────────────────────────

def _could_be(row, record, offset):
    if not record or record["project_code"] != row["project_code"]:
        return False
    if not row["created_at"]:
        return True
    at = row["created_at"] - offset
    if record["created_at"] and at < record["created_at"] - _NEAR:
        return False
    stamp = record[_STAMPS[row["action"]][0]] if row["action"] in _STAMPS else None
    return not stamp or at <= stamp + _NEAR                         # the stamp is of the latest such step


def _is_stamped(row, record, offset):
    if row["action"] not in _STAMPS or not row["created_at"]:
        return False
    time_col, user_col = _STAMPS[row["action"]]
    return bool(record[time_col]) and abs(row["created_at"] - offset - record[time_col]) <= _NEAR \
        and record[user_col] == row["action_by"]


def _sort_shared(rows, records, options):
    """Owners of the rows of one id that both a log book and a log entry have.

    Walks every way to deal the rows out in which both records only take steps
    they could take; a row is decided when all of them agree on it.
    """
    start = {(("Draft", 0), ("Draft", 0))}
    forward = [start]
    for row, allowed in zip(rows, options):
        reach = set()
        for states in forward[-1]:
            for i, code in enumerate((BOOK, ENTRY)):
                if code in allowed and (after := _next(states[i], row)):
                    reach.add((after, states[1]) if i == 0 else (states[0], after))
        forward.append(reach)

    good = {s for s in forward[-1] if _ends_ok(s[0], records[BOOK]) and _ends_ok(s[1], records[ENTRY])}
    if not good:                    # steps missing (old bugs, manual fixes): only the direct evidence counts
        return [next(iter(a)) if len(a) == 1 else UNSORTED for a in options]

    owners = []
    for row, allowed, before in zip(reversed(rows), reversed(options), reversed(forward[:-1])):
        fits, earlier = set(), set()
        for states in before:
            for i, code in enumerate((BOOK, ENTRY)):
                if code in allowed and (after := _next(states[i], row)):
                    if ((after, states[1]) if i == 0 else (states[0], after)) in good:
                        fits.add(code)
                        earlier.add(states)
        good = earlier
        owners.append(fits.pop() if len(fits) == 1 else UNSORTED)
    return owners[::-1]


def clock_offset(rows, books, entries, default=timedelta(0)):
    """How far the history's clock (database time) is ahead of the records' (UTC),
    measured on rows that can only belong to one record."""
    seen = Counter()
    for row in rows:
        fits = [r for r in (books.get(row["record_id"]), entries.get(row["record_id"]))
                if r and r["project_code"] == row["project_code"]]
        if len(fits) == 1 and row["action"] in _STAMPS and row["created_at"]:
            stamp = fits[0][_STAMPS[row["action"]][0]]
            if stamp:
                quarters = (row["created_at"] - stamp) / timedelta(minutes=15)
                if abs(quarters - round(quarters)) * 900 <= _NEAR.total_seconds() and abs(quarters) <= 56:
                    seen[round(quarters)] += 1
    return seen.most_common(1)[0][0] * timedelta(minutes=15) if seen else default


def sort_rows(rows, books, entries, offset=timedelta(0)):
    """{history id: 'log_sheet' | 'log_entry' | 'log_sheet_unsorted'}.
    rows: history rows (dicts) in id order; books / entries: {id: record dict}."""
    by_id = {}
    for row in rows:
        by_id.setdefault(row["record_id"], []).append(row)

    owner = {}
    for record_id, mine in by_id.items():
        records = {BOOK: books.get(record_id), ENTRY: entries.get(record_id)}
        options = []
        for row in mine:
            fits = {c for c, r in records.items() if _could_be(row, r, offset)}
            stamped = {c for c in fits if _is_stamped(row, records[c], offset)}
            options.append(stamped if len(stamped) == 1 else fits)
        # fits neither (its record is gone, or never took that step)
        owner.update({r["id"]: UNSORTED for r, a in zip(mine, options) if not a})
        mine, options = [r for r, a in zip(mine, options) if a], [a for a in options if a]
        if records[BOOK] and records[ENTRY]:
            found = _sort_shared(mine, records, options)
        else:
            found = [next(iter(a)) for a in options]
        owner.update(zip((r["id"] for r in mine), found))
    return owner


# ── migration ────────────────────────────────────────────────────────────────

_RECORD = ("id, project_code, workflow_status, current_level, created_at, submitted_at, submitted_by, "
           "final_approved_at, approved_by, rejected_at, rejected_by")


def _history():
    return sa.table("approval_history", *(sa.column(c) for c in (
        "id", "project_code", "module_code", "record_id", "level_no", "action", "action_by")),
        sa.column("created_at", sa.DateTime))


def upgrade():
    bind = op.get_bind()
    # sequences can lag behind MAX(id), see e1a3c5e7f9b2
    for table in ("module_master", "workflow_module_alias"):
        bind.execute(sa.text(
            f"""SELECT setval(pg_get_serial_sequence('{table}', 'id'),
                              COALESCE((SELECT MAX(id) FROM {table}), 0) + 1, false)
            WHERE pg_get_serial_sequence('{table}', 'id') IS NOT NULL"""
        ))
    for code, name in ((ENTRY, "Machinery Log Entry"), (UNSORTED, "Log Sheet (old, unsorted)")):
        bind.execute(sa.text(
            """INSERT INTO module_master (module_code, module_name, status)
            SELECT :code, :name, 'Active'
            WHERE NOT EXISTS (SELECT 1 FROM module_master WHERE module_code = :code)"""
        ), {"code": code, "name": name})
    bind.execute(sa.text(
        """INSERT INTO workflow_module_alias (module_code, approval_module_code)
        SELECT 'log_entry', COALESCE(
            (SELECT approval_module_code FROM workflow_module_alias WHERE module_code = 'log_sheet'), 'log_sheet')
        WHERE NOT EXISTS (SELECT 1 FROM workflow_module_alias WHERE module_code = 'log_entry')"""
    ))

    # nobody writes history between reading and moving it
    bind.execute(sa.text("LOCK TABLE approval_history IN SHARE ROW EXCLUSIVE MODE"))
    h = _history()
    rows = [dict(r) for r in bind.execute(
        sa.select(h).where(h.c.module_code == BOOK).order_by(h.c.id)).mappings()]
    books, entries = ({r["id"]: dict(r) for r in bind.execute(sa.text(f"SELECT {_RECORD} FROM {t}")).mappings()}
                      for t in ("machinery_log_book", "log_book_entries"))
    session = bind.execute(sa.text("SELECT EXTRACT(TIMEZONE FROM now())")).scalar() or 0
    offset = clock_offset(rows, books, entries, default=timedelta(seconds=float(session)))
    owner = sort_rows(rows, books, entries, offset)
    for code in (ENTRY, UNSORTED):
        ids = [i for i, c in owner.items() if c == code]
        for at in range(0, len(ids), 500):
            bind.execute(sa.update(h).where(h.c.id.in_(ids[at:at + 500])).values(module_code=code))

    count = Counter(owner.values())
    print(f"approval history of the log sheet: {count[BOOK]} rows stay with log books, {count[ENTRY]} moved to log "
          f"entries, {count[UNSORTED]} kept aside as unsorted")
    if count[UNSORTED]:
        print("  unsorted approval_history ids:", sorted(i for i, c in owner.items() if c == UNSORTED))


def downgrade():
    bind = op.get_bind()
    bind.execute(sa.text(
        "UPDATE approval_history SET module_code = 'log_sheet' WHERE module_code IN ('log_entry', 'log_sheet_unsorted')"))
    bind.execute(sa.text("DELETE FROM workflow_module_alias WHERE module_code = 'log_entry'"))
    # module_master rows kept on purpose, as in e1a3c5e7f9b2

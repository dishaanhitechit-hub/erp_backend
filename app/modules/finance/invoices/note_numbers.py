"""
Numbers of debit and credit notes: DB/<project>/01 and CN/<project>/01.

The user types the number (the next free one is suggested). It is unique in its project, so DB/SIRO/01
and DB/SSML/01 can both exist. 1, 01 and 001 are the same number. A rejected or cancelled note keeps
its number: a number that was once given out is not used for another document. The database has the
last word (unique index ux_…_project_no), also when two people save at the same moment.
"""
import re

from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.creditNote import CreditNoteMaster
from app.models.debitNote import DebitNoteMaster

NUMBERS = {"purchase": (DebitNoteMaster, "debit_note_no", "DB", "Debit note"),
           "sale": (CreditNoteMaster, "credit_note_no", "CN", "Credit note")}
MAX_DIGITS = 6


def prefix(kind, project_code):
    return f"{NUMBERS[kind][2]}/{project_code}/"


def parse(value):
    """'1' | '01' | 1 → 1. ValueError says what is wrong."""
    text = str(value if value is not None else "").strip()
    if not text:
        raise ValueError("Enter the note number")
    if not re.fullmatch(r"[0-9]+", text) or len(text.lstrip("0")) > MAX_DIGITS or not int(text):
        raise ValueError(f"The note number can only be digits, from 1 up to {MAX_DIGITS} digits")
    return int(text)


def full_number(kind, project_code, number):
    return f"{prefix(kind, project_code)}{number:02d}"


def holder(kind, project_code, number, exclude_id=None):
    """The note that already has this number in the project (older notes are plain: 001), or None."""
    M, field = NUMBERS[kind][:2]
    q = M.query.filter(M.project_code == project_code, getattr(M, field).in_(
        [full_number(kind, project_code, number), f"{number:03d}", f"{number:02d}", str(number)]))
    return (q.filter(M.id != exclude_id) if exclude_id else q).first()


def _used(kind, project_code):
    """{number: note id} of the project."""
    return used_in(kind, [project_code]).get(project_code, {})


def used_in(kind, project_codes):
    """{project: {number: note id}} in one query, read from the index alone (older notes are plain: 001)."""
    M, field = NUMBERS[kind][:2]
    out = {}
    for code, i, no in db.session.query(M.project_code, M.id, getattr(M, field)).filter(M.project_code.in_(list(project_codes))):
        m = re.search(r"([0-9]+)$", no or "")
        if m:
            out.setdefault(code, {})[int(m.group(1))] = i
    return out


def next_number(kind, project_code, used=None):
    """One more than the highest number of the project."""
    return max(_used(kind, project_code) if used is None else used, default=0) + 1


def taken_message(kind, project_code, note, used=None):
    when = f", {note.entry_date:%d-%m-%Y}" if note.entry_date else ""
    return (f"{NUMBERS[kind][3]} {getattr(note, NUMBERS[kind][1])} already exists in {project_code} "
            f"({(note.workflow_status or '').replace('_', ' ')}{when}). Next free number: {next_number(kind, project_code, used):02d}")


def set_number(kind, note, value):
    """Put the typed number on a note; without one a new note takes the next number, a saved one keeps its own."""
    field = NUMBERS[kind][1]
    if value in (None, ""):
        if getattr(note, field):
            return
        number = next_number(kind, note.project_code)
    else:
        number = parse(value)
    with db.session.no_autoflush:
        other = holder(kind, note.project_code, number, note.id)
    if other:
        raise ValueError(taken_message(kind, note.project_code, other))
    setattr(note, field, full_number(kind, note.project_code, number))


def save_error(kind, error):
    """(message, http code) for a failed save: the same number saved by somebody else in between is no crash."""
    if isinstance(error, IntegrityError) and re.search(r"_project_no|(debit|credit)_note_no", str(error.orig)):
        return f"{NUMBERS[kind][3]} number was just used by someone else. Choose another number and save again", 400
    return str(error), 400 if isinstance(error, ValueError) else 500


def check(kind, project_code, value=None, exclude_id=None):
    """What the form shows beside the number box: the fixed part, the next number, and why a typed one can't be used."""
    used = _used(kind, project_code)          # one query for the next number and for the typed one
    out = {"prefix": prefix(kind, project_code), "next": f"{next_number(kind, project_code, used):02d}", "error": None}
    if value not in (None, ""):
        try:
            number = parse(value)
            holder_id = used.get(number)
            out["number"], out["full"] = f"{number:02d}", full_number(kind, project_code, number)
            if holder_id and holder_id != exclude_id:
                out["error"] = taken_message(kind, project_code, db.session.get(NUMBERS[kind][0], holder_id), used)
        except ValueError as e:
            out["error"] = str(e)
    return out

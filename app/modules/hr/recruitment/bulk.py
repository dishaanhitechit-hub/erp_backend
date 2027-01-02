"""
Many candidates at once: rows of an Excel list (no CV), or the details read from many CV files.

POST /hr/recruitment/candidates/bulk
  { rows: [{ rowNo, name, mobile, email, …, resume_url?, cv? }], job_opening_id?, dry_run? }

job_opening_id empty = the candidate database. Every row gets a result:
  ok         will be added
  attach     a CV for somebody already listed without one: it is added to them, blank fields are filled
  duplicate  already listed (or twice in this upload): skipped unless the row has allow_duplicate
  error      must be corrected first
dry_run only checks. An import saves the ok / attach rows and leaves the others out.
"""
import re
from datetime import date, datetime

from app.extensions import db
from app.models.recruitment import Candidate, JobOpening
from app.response import res
from .service import (
    SOURCES, _blank, _job_id, _mobile_key, _user_name, _vacancy_problem, add_candidate, fill_from_cv,
)

MAX_ROWS = 1000
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
DATE_FORMATS = ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%d-%b-%Y", "%d %b %Y", "%d-%m-%y", "%d/%m/%y")
LABELS = {
    "name": "Name", "mobile": "Mobile", "email": "Email", "designation": "Designation",
    "total_experience": "Experience", "current_company": "Current Company",
    "current_designation": "Current Designation", "current_location": "Location", "skills": "Skills",
    "education": "Education", "current_ctc": "Current CTC", "expected_ctc": "Expected CTC",
    "notice_period": "Notice Period", "source": "Source", "notes": "Notes",
}


def _text(v):
    return "" if v is None else str(v).replace("\x00", "").strip()


def _day(text):
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text.split("T")[0], fmt).date()
        except ValueError:
            continue
    return None


def _same_person(a, b):
    """A mobile can be shared (an agent's number on many CVs), so the names must have a word in common."""
    words = lambda s: {w for w in re.findall(r"\w+", (s or "").lower()) if len(w) > 2}  # noqa: E731
    return bool(words(a) & words(b))


def _read_row(raw):
    """(clean row, errors, warnings)"""
    row = {k: _text(raw.get(k)) for k in LABELS}
    errors, warnings = [], []
    if not row["name"]:
        errors.append("Name is missing")
    for k, label in LABELS.items():
        limit = getattr(Candidate.__table__.c[k].type, "length", None)
        if limit and len(row[k]) > limit:
            errors.append(f"{label} is longer than {limit} letters")
    if row["mobile"] and not _mobile_key(row["mobile"]):
        errors.append("Mobile needs 10 digits")
    if row["email"] and not EMAIL_RE.fullmatch(row["email"]):
        errors.append("Email is not correct")
    if not row["mobile"] and not row["email"]:
        warnings.append("No mobile or email, so a repeat can't be found")
    if row["source"]:
        known = next((s for s in SOURCES if s.lower() == row["source"].lower()), None)
        if not known:
            warnings.append(f"Source '{row['source']}' is not in the list, saved as Other")
        row["source"] = known or "Other"
    row["applied_date"] = None
    day = _text(raw.get("applied_date"))
    if day:
        row["applied_date"] = _day(day)
        if not row["applied_date"]:
            errors.append(f"Date '{day}' is not correct, use DD-MM-YYYY")
        elif row["applied_date"] > date.today() or row["applied_date"].year < 1980:
            errors.append(f"Date {day} is not possible")
    row["resume_url"] = _text(raw.get("resume_url")) or None
    return row, errors, warnings


class _Known:
    """Everybody already listed, found by email or the last 10 digits of the mobile."""

    def __init__(self):
        self.by = {}
        cols = (Candidate.id, Candidate.name, Candidate.email, Candidate.mobile, Candidate.job_opening_id,
                Candidate.stage, Candidate.resume_url)
        for c in db.session.query(*cols).order_by(Candidate.id.desc()).all():
            for k in self.keys(c.email, c.mobile):
                self.by.setdefault(k, []).append(c)

    @staticmethod
    def keys(email, mobile):
        return [k for k in ((email or "").strip().lower(), _mobile_key(mobile)) if k]

    def find(self, row):
        found = {c.id: c for k in self.keys(row["email"], row["mobile"]) for c in self.by.get(k, [])}
        return list(found.values())


def _check(rows, job_id):
    known, seen, attached, out = _Known(), {}, set(), []
    titles = dict(db.session.query(JobOpening.id, JobOpening.title).all())
    for i, raw in enumerate(rows, start=1):
        row, errors, warnings = _read_row(raw)
        item = {"rowNo": raw.get("rowNo") or i, "result": "ok", "message": "", "candidate_id": None, "row": row}
        out.append(item)
        if errors:
            item.update(result="error", message=". ".join(errors))
            continue
        matches = known.find(row)
        here = [c for c in matches
                if (c.job_opening_id == job_id if job_id else c.job_opening_id is None and c.stage == "Applied")]
        keys = known.keys(row["email"], row["mobile"])
        twin = next((seen[k] for k in keys if k in seen), None)
        allowed = raw.get("allow_duplicate") is True
        if row["resume_url"] and not allowed and twin is None:
            # a CV that comes later: for the database look at every vacancy too, the person may be tagged by now
            bare = next((c for c in (here + ([] if job_id else matches))
                         if not c.resume_url and c.id not in attached and _same_person(c.name, row["name"])), None)
            if bare:
                attached.add(bare.id)
                for k in keys:
                    seen.setdefault(k, item["rowNo"])
                where = titles.get(bare.job_opening_id) or "candidate database"
                item.update(result="attach", candidate_id=bare.id, message=f"CV will be added to {bare.name} ({where})")
                continue
        if twin is not None and not allowed:
            item.update(result="duplicate", message=f"Same mobile / email as row {twin}")
            continue
        if here and not allowed:
            item.update(result="duplicate", message=f"{here[0].name} is already in "
                        + (f"this vacancy ({here[0].stage})" if job_id else "the candidate database"))
            continue
        for k in keys:
            seen.setdefault(k, item["rowNo"])
        if matches and not here:
            c = matches[0]
            warnings.append(f"Also listed as {c.name} in {titles.get(c.job_opening_id) or 'the candidate database'} ({c.stage})")
        item["message"] = ". ".join(warnings)
    return out


def _cv_of(raw):
    cv = raw.get("cv") if isinstance(raw.get("cv"), dict) else {}
    fields = cv.get("fields") if isinstance(cv.get("fields"), dict) else {}
    return fields, cv.get("method")


def bulk_candidates(data):
    rows = data.get("rows")
    if not isinstance(rows, list) or not rows or not all(isinstance(r, dict) for r in rows):
        return res("No rows to add", {}, 400)
    if len(rows) > MAX_ROWS:
        return res(f"Add at most {MAX_ROWS} candidates at a time.", {}, 400)
    job_id = None
    if not _blank(data.get("job_opening_id")):
        job_id = _job_id(data["job_opening_id"])
        problem = _vacancy_problem(JobOpening.query.get(job_id) if job_id else None)
        if problem:
            return res(problem[0], {}, problem[1])

    checked = _check(rows, job_id)
    counts = {k: sum(1 for c in checked if c["result"] == k) for k in ("ok", "attach", "duplicate", "error")}
    result = {"rows": [{k: v for k, v in c.items() if k != "row"} for c in checked], "counts": counts}
    if data.get("dry_run"):
        return res("Checked", result)

    user = _user_name()
    for raw, item in zip(rows, checked):
        fields, method = _cv_of(raw)
        row = item["row"]
        if item["result"] == "ok":
            score = fields.get("match_score") if job_id else None
            add_candidate({
                **row, "cv_summary": fields.get("summary"), "match_score": score,
                "match_notes": fields.get("match_notes") if score is not None else None,
                "cv_parsed": fields if method == "ai" else None,
            }, job_id, user, how="Added from CV" if row["resume_url"] else "Added from the Excel list")
        elif item["result"] == "attach":
            c = Candidate.query.get(item["candidate_id"])
            c.resume_url = row["resume_url"]
            # what HR corrected on screen counts before what the reader found
            typed = {k: row[k] for k in ("email", "mobile", "current_location", "current_company", "current_designation",
                                         "total_experience", "current_ctc", "expected_ctc", "notice_period") if row[k]}
            if c.job_opening_id != job_id or not job_id:
                fields = {**fields, "match_score": None}     # the fit was not read against their vacancy
            fill_from_cv(c, {"fields": {**fields, **typed}, "method": method})
            if _blank(c.designation) and row["designation"]:
                c.designation = row["designation"]
    db.session.commit()
    done = counts["ok"] + counts["attach"]
    parts = [f"{counts['ok']} added"] + ([f"{counts['attach']} CVs added to people already listed"] if counts["attach"] else [])
    return res(", ".join(parts) if done else "Nothing was added", result, 201 if done else 400)

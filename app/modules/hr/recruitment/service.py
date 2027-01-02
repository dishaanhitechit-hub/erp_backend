import json
import random
import re
import string
import time
from datetime import date, timedelta

from flask_jwt_extended import get_jwt_identity
from sqlalchemy import func

from app.extensions import db
from app.response import res
from app.models.recruitment import (
    JobOpening, Candidate, Interview, CandidateStageHistory,
    PIPELINE_STAGES, PARKED_STAGES, CLOSED_STAGES, ALL_STAGES, REASONS, INTERVIEW_MODES,
    JOB_STATUSES, parsed_json,
)
from .rich_text import MAX_HTML, save_picture, to_html
from app.models.employee import Employee
from app.modules.hr.access import hr_users, in_hr

SOURCES = ["LinkedIn", "Naukri", "Indeed", "Referral", "Job Portal", "Walk-in", "Campus", "Consultant", "Company Website", "Other"]
ROUNDS = ["Screening Call", "Technical R1", "Technical R2", "HR Round", "Panel Interview", "Final Round"]
# Every candidate starts here — the other stages are reached step by step (flow_lock).
ENTRY_STAGES = ["Applied"]

PROFILE_FIELDS = [
    "name", "email", "mobile", "resume_url", "notes", "current_ctc", "expected_ctc",
    "notice_period", "source", "applied_date", "current_location", "current_company",
    "current_designation", "total_experience", "skills", "education", "cv_summary",
    "match_score", "match_notes", "job_opening_id", "designation",
]


def _user_name():
    from app.models.user import User

    try:
        uid = get_jwt_identity()
        user = User.query.get(int(uid)) if uid else None
        return user.username if user else None
    except Exception:
        return None


def _blank(v):
    return v is None or (isinstance(v, str) and not v.strip())


def _clean(v):
    if isinstance(v, str):
        v = v.strip()
        return v or None
    return v


def _job_id(v):
    """Vacancy id from a form: a number, or None when left empty."""
    try:
        return int(v) or None
    except (TypeError, ValueError):
        return None


def _vacancy_problem(job):
    """(message, code) when candidates can't be added to this vacancy, else None."""
    if not job:
        return "Vacancy not found", 404
    if job.status == "Draft":
        return "This vacancy is a draft. Post it before adding candidates.", 400
    if job.status == "Closed":
        return "This vacancy is closed — reopen it to add candidates.", 400
    return None


def _mobile_key(m):
    digits = re.sub(r"\D", "", m or "")
    return digits[-10:] if len(digits) >= 10 else None


# ─── Meta ────────────────────────────────────────────────────────

def get_meta():
    return res("ok", {
        "pipeline_stages": PIPELINE_STAGES,
        "parked_stages": PARKED_STAGES,
        "closed_stages": CLOSED_STAGES,
        "entry_stages": ENTRY_STAGES,
        "reasons": REASONS,
        "sources": SOURCES,
        "rounds": ROUNDS,
        "interview_modes": INTERVIEW_MODES,
    })


# ─── Vacancies ───────────────────────────────────────────────────

def _my_id():
    try:
        return int(get_jwt_identity())
    except (TypeError, ValueError):
        return None


def _job_shown(j):
    d = j.to_dict()
    d["mine"] = bool(j.raised_by and j.raised_by == _my_id())
    if not in_hr() and not j.show_salary:
        d["salary_band"] = None
    return d


def _no_salary(d):
    """Outside an HR login nobody sees what a candidate earns or asks."""
    if not in_hr():
        d["current_ctc"] = d["expected_ctc"] = None
        d.pop("letters", None)
        d.pop("employee_id", None)
    return d


def _raise_only(data):
    """A vacancy written outside an HR login is a draft: HR decides on salary, website and posting."""
    return {**{k: v for k, v in data.items() if k not in ("salary_band", "show_salary")},
            "status": "Draft", "show_on_website": False}


def get_job_openings(data):
    q = JobOpening.query
    if not in_hr():                          # other people's drafts are not theirs to see
        q = q.filter(db.or_(JobOpening.status != "Draft", JobOpening.raised_by == _my_id()))
    search = data.get("search", "").strip()
    status = data.get("status", "").strip()
    dept = data.get("department", "").strip()

    if search:
        q = q.filter(
            db.or_(
                JobOpening.title.ilike(f"%{search}%"),
                JobOpening.department.ilike(f"%{search}%"),
            )
        )
    if status:
        q = q.filter(JobOpening.status == status)
    if dept:
        q = q.filter(JobOpening.department == dept)

    jobs = q.order_by(JobOpening.created_at.desc()).all()
    return res("ok", [_job_shown(j) for j in jobs])


RICH_FIELDS = ("description", "requirements", "assessment")


def _job_problem(data):
    if data.get("status") is not None and data["status"] not in JOB_STATUSES:
        return "Unknown vacancy status."
    if any(len(str(data.get(f) or "")) > MAX_HTML for f in RICH_FIELDS):
        return "The text is too long."
    return None


def upload_job_picture(file):
    url, problem = save_picture(file)
    return res(problem, {}, 400) if problem else res("Picture added", {"url": url}, 201)


def create_job_opening(data):
    if not in_hr():
        data = _raise_only(data)
    if not data.get("title"):
        return res("title is required", {}, 400)
    problem = _job_problem(data)
    if problem:
        return res(problem, {}, 400)

    job = JobOpening(
        title=data["title"],
        department=data.get("department"),
        location=data.get("location"),
        openings_count=data.get("openings_count", 1),
        experience_required=data.get("experience_required"),
        job_type=data.get("job_type"),
        status=data.get("status", "Open"),
        description=to_html(data.get("description")),
        salary_band=data.get("salary_band"),
        deadline=data.get("deadline") or None,
        requirements=to_html(data.get("requirements")),
        assessment=to_html(data.get("assessment")),
        assessment_required=data.get("assessment_required") is True,
        show_on_website=data.get("show_on_website") is True,
        show_salary=data.get("show_salary") is True,
    )
    job.raised_by = _my_id()
    db.session.add(job)
    db.session.commit()
    if not in_hr():
        from app.modules.hr.timeoff.common import notify
        notify(hr_users(), kind="hr_vacancy", title=f"Vacancy raised: {job.title}",
               body=f"{_user_name() or 'Somebody'} asks for {job.openings_count or 1} person(s). Check the draft and post it.",
               link_path="/hr-management/employee/recruitment")
        return res("Vacancy sent to HR", _job_shown(job), 201)
    return res("Job opening created", _job_shown(job), 201)


def update_job_opening(job_id, data):
    job = JobOpening.query.get(job_id)
    if not job:
        return res("Job opening not found", {}, 404)
    if not in_hr():
        if job.status != "Draft" or job.raised_by != _my_id():
            return res("Only HR can change this vacancy", {}, 403)
        data = _raise_only(data)
    problem = _job_problem(data)
    if problem:
        return res(problem, {}, 400)
    if data.get("status") == "Draft" and job.status != "Draft":
        return res("A posted vacancy can't go back to draft. Put it on hold instead.", {}, 400)

    for f in ["title", "department", "location", "openings_count",
              "experience_required", "job_type", "status",
              "salary_band", "deadline"]:
        if f in data:
            setattr(job, f, data[f] if data[f] != "" else None)
    for f in RICH_FIELDS:
        if f in data:
            setattr(job, f, to_html(data[f]))
    for f in ("show_on_website", "show_salary", "assessment_required"):
        if f in data:
            setattr(job, f, data[f] is True)

    db.session.commit()
    return res("Job opening updated", _job_shown(job))


# ─── Candidates ──────────────────────────────────────────────────

def get_candidates(data):
    q = Candidate.query
    job_id = data.get("jobId")
    stage = (data.get("stage") or "").strip()
    group = (data.get("group") or "").strip()
    reason = (data.get("reason") or "").strip()
    search = (data.get("search") or "").strip()

    if job_id:
        q = q.filter(Candidate.job_opening_id == job_id)
    if stage:
        q = q.filter(Candidate.stage == stage)
    if group == "database":
        q = q.filter(Candidate.in_database_sql())
    elif group in ("pipeline", "active"):
        q = q.filter(db.not_(Candidate.in_database_sql()))
    if group == "pipeline":
        q = q.filter(Candidate.stage.in_(PIPELINE_STAGES))
    elif group == "active":
        q = q.filter(Candidate.stage.in_([s for s in PIPELINE_STAGES if s != "Joined"]))
    elif group == "parked":
        q = q.filter(Candidate.stage.in_(PARKED_STAGES))
    elif group == "closed":
        q = q.filter(Candidate.stage.in_(CLOSED_STAGES))
    if reason:
        q = q.filter(Candidate.status_reason == reason)
    if search:
        like = f"%{search}%"
        q = q.filter(
            db.or_(
                Candidate.name.ilike(like),
                Candidate.email.ilike(like),
                Candidate.mobile.ilike(like),
                Candidate.skills.ilike(like),
                Candidate.current_company.ilike(like),
                Candidate.designation.ilike(like),
                Candidate.current_designation.ilike(like),
            )
        )

    candidates = q.order_by(Candidate.created_at.desc()).all()
    notes = _latest_notes([c.id for c in candidates])
    out = []
    for c in candidates:
        d = c.to_dict()
        d["last_note"] = notes.get(c.id)
        out.append(_no_salary(d))
    return res("ok", out)


def _latest_notes(ids):
    """Latest stage move of each candidate that carries a reason or remarks: the
    'why' HR wrote when moving, parking or rejecting them."""
    if not ids:
        return {}
    rows = (CandidateStageHistory.query
            .filter(CandidateStageHistory.candidate_id.in_(ids))
            .filter(db.or_(CandidateStageHistory.reason.isnot(None), CandidateStageHistory.remarks.isnot(None)))
            .order_by(CandidateStageHistory.candidate_id, CandidateStageHistory.changed_at.desc(),
                      CandidateStageHistory.id.desc())
            .all())
    out = {}
    for h in rows:
        if h.candidate_id in out:
            continue
        out[h.candidate_id] = {
            "from_stage": h.from_stage, "to_stage": h.to_stage, "reason": h.reason, "remarks": h.remarks,
            "by": h.changed_by, "at": h.changed_at.isoformat() if h.changed_at else None,
        }
    return out


def get_candidate_detail(candidate_id):
    c = Candidate.query.get(candidate_id)
    if not c:
        return res("Candidate not found", {}, 404)
    d = c.to_dict()
    d["locks"] = {s: flow_lock(c, s) for s in PIPELINE_STAGES if s != c.stage} if c.stage != "Joined" else {}
    d["track_url"] = c.track_url
    d["history"] = [h.to_dict() for h in c.stage_history]
    d["interviews"] = [
        i.to_dict() for i in sorted(c.interviews, key=lambda i: (str(i.scheduled_date or ""), i.scheduled_time or ""))
    ]
    parsed = parsed_json(c.cv_parsed) or {}
    d["work_history"] = parsed.get("work_history") or []
    d["education_list"] = parsed.get("education") or []
    d["letters"] = [
        {"id": l.id, "letter_type": l.letter_type, "ref_no": l.ref_no, "status": l.status,
         "letter_date": str(l.letter_date) if l.letter_date else None}
        for l in sorted(c.letters, key=lambda l: l.id, reverse=True) if l.status != "Cancelled"
    ]
    emp_id = next((l.employee_id for l in c.letters if l.employee_id), None)
    d["employee_id"] = emp_id
    return res("ok", _no_salary(d))


def find_duplicates(email=None, mobile=None, exclude_id=None):
    """Earlier applications with the same email or the same last 10 mobile digits."""
    conds = []
    if email and email.strip():
        conds.append(func.lower(Candidate.email) == email.strip().lower())
    key = _mobile_key(mobile)
    if key:
        conds.append(func.regexp_replace(Candidate.mobile, r"\D", "", "g").like(f"%{key}"))
    if not conds:
        return []
    q = Candidate.query.filter(db.or_(*conds))
    if exclude_id:
        q = q.filter(Candidate.id != exclude_id)
    return [
        {
            "id": c.id, "name": c.name, "email": c.email, "mobile": c.mobile,
            "job_title": c.job_opening.title if c.job_opening else None,
            "job_opening_id": c.job_opening_id, "stage": c.stage, "in_database": c.in_database,
            "status_reason": c.status_reason, "stage_before_exit": c.stage_before_exit,
            "applied_date": str(c.applied_date) if c.applied_date else None,
        }
        for c in q.order_by(Candidate.created_at.desc()).limit(20).all()
    ]


def create_candidate(data):
    name = _clean(data.get("name"))
    if not name:
        return res("Name is required", {}, 400)
    # no vacancy = the CV goes into the candidate database, to be tagged to one later
    job_id = None
    if not _blank(data.get("job_opening_id")):
        job_id = _job_id(data["job_opening_id"])
        problem = _vacancy_problem(JobOpening.query.get(job_id) if job_id else None)
        if problem:
            return res(problem[0], {}, problem[1])

    stage = data.get("stage") or "Applied"
    if stage not in ENTRY_STAGES:
        return res(f"A new candidate can start at {', '.join(ENTRY_STAGES)} only.", {}, 400)

    dups = find_duplicates(data.get("email"), data.get("mobile"))
    same_job = [d for d in dups if (d["job_opening_id"] == job_id if job_id else d["in_database"])]
    if same_job and not data.get("allow_duplicate"):
        return res(
            f"{same_job[0]['name']} has already applied for this vacancy (stage: {same_job[0]['stage']})." if job_id
            else f"{same_job[0]['name']} is already in the candidate database.",
            {"duplicates": dups}, 409,
        )
    candidate = add_candidate(data, job_id, _user_name(), stage, earlier=len(dups))
    db.session.commit()
    return res("Candidate added", candidate.to_dict(), 201)


def add_candidate(data, job_id, user, stage="Applied", earlier=0, how=None):
    """Put a checked candidate into the session with the first history line. The caller saves."""
    skills = data.get("skills")
    if isinstance(skills, list):
        skills = ", ".join(s for s in skills if s)
    education = data.get("education")
    if isinstance(education, list):
        education = "; ".join(
            ", ".join(x for x in (e.get("degree"), e.get("institute"), e.get("year")) if x)
            for e in education if isinstance(e, dict)
        )
    cv_parsed = data.get("cv_parsed")

    candidate = Candidate(
        job_opening_id=job_id,
        designation=_clean(data.get("designation")),
        name=_clean(data.get("name")),
        email=_clean(data.get("email")),
        mobile=_clean(data.get("mobile")),
        resume_url=_clean(data.get("resume_url")),
        stage=stage,
        applied_date=data.get("applied_date") or date.today(),
        notes=_clean(data.get("notes")),
        current_ctc=_clean(data.get("current_ctc")),
        expected_ctc=_clean(data.get("expected_ctc")),
        notice_period=_clean(data.get("notice_period")),
        source=_clean(data.get("source")),
        current_location=_clean(data.get("current_location")),
        current_company=_clean(data.get("current_company")),
        current_designation=_clean(data.get("current_designation")),
        total_experience=_clean(data.get("total_experience")),
        skills=_clean(skills),
        education=_clean(education),
        cv_summary=_clean(data.get("cv_summary")),
        cv_parsed=json.dumps(cv_parsed) if isinstance(cv_parsed, dict) else None,
        match_score=data.get("match_score") if isinstance(data.get("match_score"), int) else None,
        match_notes=_clean(data.get("match_notes")),
        created_by=user,
        stage_changed_at=func.now(),
    )
    db.session.add(candidate)
    db.session.flush()
    remark = how or ("Added from CV" if candidate.resume_url else "Added")
    if not job_id:
        remark += " to the candidate database"
    if earlier:
        remark += f" — {earlier} earlier application(s) with the same email / mobile"
    db.session.add(CandidateStageHistory(
        candidate_id=candidate.id, from_stage=None, to_stage=stage, remarks=remark, changed_by=user,
    ))
    return candidate


def update_candidate(candidate_id, data):
    """Edit profile fields. A 'stage' in the body is passed to move_stage (old callers)."""
    candidate = Candidate.query.get(candidate_id)
    if not candidate:
        return res("Candidate not found", {}, 404)

    if data.get("stage") and data["stage"] != candidate.stage:
        return move_stage(candidate_id, data)

    if "name" in data and _blank(data["name"]):
        return res("Name is required", {}, 400)
    if "job_opening_id" in data:
        raw = data["job_opening_id"]
        job_id = _job_id(raw)
        if not job_id and not _blank(raw):
            return res("Vacancy not found", {}, 404)
        data = {**data, "job_opening_id": job_id}
        if job_id != candidate.job_opening_id:
            refused = _change_vacancy(candidate, job_id, data)
            if refused:
                return refused

    for f in PROFILE_FIELDS:
        if f in data:
            v = data[f]
            if f == "skills" and isinstance(v, list):
                v = ", ".join(s for s in v if s)
            setattr(candidate, f, _clean(v) if f != "match_score" else v)

    db.session.commit()
    return res("Candidate updated", candidate.to_dict())


def _change_vacancy(candidate, job_id, data):
    """Tag a database candidate to a vacancy, move to another one, or back to the database.
    Returns the refusal, or None when the change is fine (the caller sets the vacancy and saves)."""
    if candidate.stage in ("Offer", "Joined"):
        return res("Vacancy can't be changed after an offer.", {}, 400)
    note = None
    if not job_id:
        if candidate.stage != "Applied" or candidate.application_no:
            return res("Only a candidate at Applied, added by HR, can go back to the candidate database.", {}, 400)
        note = "Moved to the candidate database"
        candidate.match_score = candidate.match_notes = None   # the fit was against the old vacancy
    else:
        job = JobOpening.query.get(job_id)
        problem = _vacancy_problem(job)
        if problem:
            return res(problem[0], {}, problem[1])
        if candidate.in_database:
            same = [d for d in find_duplicates(data.get("email", candidate.email), data.get("mobile", candidate.mobile),
                                               candidate.id) if d["job_opening_id"] == job_id]
            if same and not data.get("allow_duplicate"):
                return res(f"{same[0]['name']} has already applied for this vacancy (stage: {same[0]['stage']}).",
                           {"duplicates": same}, 409)
            note = f"Tagged to vacancy: {job.title}"
    if note:
        candidate.stage_changed_at = func.now()   # days in stage count from here
        db.session.add(CandidateStageHistory(candidate_id=candidate.id, from_stage=None, to_stage=candidate.stage,
                                             remarks=note, changed_by=_user_name()))
    return None


def interview_passed(candidate):
    """The latest interview result is Select. Earlier rounds don't matter, so rounds can be skipped."""
    results = [i for i in candidate.interviews if i.status == "Completed" and i.decision]
    return bool(results) and max(results, key=lambda i: (str(i.scheduled_date or ""), i.id)).decision == "Select"


def _letter_state(candidate, letter_type):
    """'Accepted' / 'Issued' / None. Records from before letters were stored only have the old flag."""
    letters = [l for l in candidate.letters if l.letter_type == letter_type and l.status != "Cancelled"]
    if not letters:
        old = candidate.offer_letter_generated if letter_type == "offer" else candidate.appointment_letter_generated
        return "Accepted" if old else None
    states = {l.status for l in letters}
    return "Accepted" if "Accepted" in states else "Issued" if "Issued" in states else None


def flow_lock(candidate, to_stage, passed_now=False):
    """
    The locked flow: one step at a time, and each step needs its proof. Returns what is
    missing, or None when the step is open. Going back (or resuming where they were) is
    never locked here. passed_now: a Select result is being saved in this same request.
    """
    cur = candidate.stage
    outside = cur not in PIPELINE_STAGES
    at = (candidate.stage_before_exit or "Applied") if outside else cur
    now, to = PIPELINE_STAGES.index(at), PIPELINE_STAGES.index(to_stage)
    if to <= now:
        return None
    if outside:
        return f"Bring the candidate back to {at} first, then continue step by step."
    if to > now + 1:
        return f"Stages can't be skipped. The next step after {at} is {PIPELINE_STAGES[now + 1]}."
    if to_stage == "Interview" and not any(i.status in ("Scheduled", "Completed") for i in candidate.interviews):
        return "Schedule an interview — the candidate then moves to Interview."
    if to_stage == "Selected" and not (passed_now or interview_passed(candidate)):
        return "Record the interview result as Select first."
    if to_stage == "Offer" and not _letter_state(candidate, "offer"):
        return "Issue the offer letter — the candidate then moves to Offer."
    if to_stage == "Joined":
        if _letter_state(candidate, "offer") != "Accepted":
            return "Record the candidate's acceptance on the offer letter first."
        state = _letter_state(candidate, "appointment")
        if not state:
            return "Issue the appointment letter first."
        if state != "Accepted":
            return "Record the candidate's acceptance on the appointment letter first."
    return None


def _check_move(candidate, to_stage, reason, remarks, passed_now=False):
    """Return an error message, or None when the move is allowed."""
    cur = candidate.stage
    if to_stage not in ALL_STAGES:
        return f"Unknown stage '{to_stage}'."
    if to_stage == cur:
        return f"Candidate is already at {cur}."
    if cur == "Joined":
        return "Candidate has already joined — the record is closed."
    if candidate.in_database:
        return "This candidate is in the candidate database. Tag them to a vacancy first."

    if to_stage in PARKED_STAGES or to_stage in CLOSED_STAGES:
        if not reason:
            return f"Select the reason for {to_stage}."
        if reason not in REASONS.get(to_stage, []):
            return f"'{reason}' is not a valid reason for {to_stage}."
        if reason == "Other" and _blank(remarks):
            return "Write the remarks when the reason is 'Other'."
        at = cur if cur in PIPELINE_STAGES else candidate.stage_before_exit
        if to_stage == "Offer Declined" and at not in ("Selected", "Offer"):
            return "Offer Declined is only for candidates who were Selected or given an Offer."
        if to_stage in CLOSED_STAGES and cur in CLOSED_STAGES:
            return f"Candidate is already closed ({cur}). Reopen them first."
        return None

    # moving into the pipeline
    if cur in CLOSED_STAGES and _blank(remarks):
        return f"Write remarks on why this {cur.lower()} candidate is being reopened."
    lock = flow_lock(candidate, to_stage, passed_now)
    if lock:
        return lock
    if cur in PIPELINE_STAGES and PIPELINE_STAGES.index(to_stage) < PIPELINE_STAGES.index(cur) and _blank(remarks):
        return f"Write remarks for moving back from {cur} to {to_stage}."
    return None


def _apply_move(candidate, to_stage, reason=None, remarks=None, follow_up_date=None, user=None):
    cur = candidate.stage
    if to_stage in PARKED_STAGES or to_stage in CLOSED_STAGES:
        if cur in PIPELINE_STAGES:
            candidate.stage_before_exit = cur
        candidate.status_reason = reason
        candidate.status_remarks = _clean(remarks)
        candidate.follow_up_date = (follow_up_date or None) if to_stage in PARKED_STAGES else None
    else:
        candidate.stage_before_exit = None
        candidate.status_reason = None
        candidate.status_remarks = None
        candidate.follow_up_date = None
    candidate.stage = to_stage
    candidate.stage_changed_at = func.now()
    db.session.add(CandidateStageHistory(
        candidate_id=candidate.id, from_stage=cur, to_stage=to_stage,
        reason=reason if (to_stage in PARKED_STAGES or to_stage in CLOSED_STAGES) else None,
        remarks=_clean(remarks), changed_by=user,
    ))


def move_stage(candidate_id, data):
    candidate = Candidate.query.get(candidate_id)
    if not candidate:
        return res("Candidate not found", {}, 404)

    to_stage = (data.get("stage") or "").strip()
    reason = _clean(data.get("reason"))
    remarks = data.get("remarks") if "remarks" in data else data.get("notes")
    err = _check_move(candidate, to_stage, reason, remarks)
    if err:
        return res(err, {}, 400)

    # Clearing screening = decide how they will be interviewed.
    mode = _clean(data.get("interview_mode"))
    if mode and mode not in INTERVIEW_MODES:
        return res(f"Interview mode must be one of: {', '.join(INTERVIEW_MODES)}.", {}, 400)
    if to_stage == "Shortlisted" and not mode and not candidate.interview_mode:
        return res("Select the interview mode (Phone, Video Call or In-Person) to shortlist.", {}, 400)
    if mode:
        candidate.interview_mode = mode
        if not _clean(remarks):
            remarks = f"Interview mode: {mode}"
        elif mode not in remarks:
            remarks = f"{remarks.strip()} (interview mode: {mode})"

    _apply_move(candidate, to_stage, reason, remarks, data.get("follow_up_date"), _user_name())

    # Rejecting / withdrawing cancels interviews still scheduled.
    if to_stage in CLOSED_STAGES:
        for iv in candidate.interviews:
            if iv.status == "Scheduled":
                iv.status = "Cancelled"

    # saved together: a candidate is never Joined without an employee and a checklist
    if to_stage == "Joined":
        start_joining(candidate, data.get("date_of_joining"))
    db.session.commit()

    return res(f"Moved to {to_stage}", candidate.to_dict())


def fill_from_cv(candidate, parsed):
    """Fill the profile fields that are still blank from a read CV. Returns the names filled."""
    f = parsed["fields"]
    filled = []
    for key in ("email", "mobile", "current_location", "current_company", "current_designation",
                "total_experience", "current_ctc", "expected_ctc", "notice_period"):
        if _blank(getattr(candidate, key)) and f.get(key):
            setattr(candidate, key, f[key])
            filled.append(key)
    if _blank(candidate.skills) and f.get("skills"):
        candidate.skills = ", ".join(f["skills"])
        filled.append("skills")
    if _blank(candidate.education) and f.get("education"):
        candidate.education = "; ".join(
            ", ".join(x for x in (e.get("degree"), e.get("institute"), e.get("year")) if x) for e in f["education"]
        )
        filled.append("education")
    if f.get("summary"):
        candidate.cv_summary = f["summary"]
    if f.get("match_score") is not None:
        candidate.match_score = f["match_score"]
        candidate.match_notes = f.get("match_notes")
    if parsed["method"] == "ai":
        candidate.cv_parsed = json.dumps(f)
    return filled


def read_candidate_cv(candidate_id):
    """"Read with AI": the stored CV of a candidate, for profile fields that are still blank."""
    import os
    from app.cloudinary_uploader import local_path_from_url
    from .cv_reader import read_cv, CvError

    candidate = Candidate.query.get(candidate_id)
    if not candidate:
        return res("Candidate not found", {}, 404)
    path = local_path_from_url(candidate.resume_url) if candidate.resume_url else None
    if not path or not os.path.isfile(path):
        return res("The CV file was not found on the server. Please upload it again.", {}, 404)
    with open(path, "rb") as f:
        data = f.read()
    try:
        parsed = read_cv(data, os.path.basename(path), candidate.job_opening, use_ai=True)
    except CvError as e:
        return res(str(e), {}, 400)
    if parsed["method"] != "ai":
        return res(parsed["warning"], {}, 503)
    candidate = Candidate.query.get(candidate_id)
    filled = fill_from_cv(candidate, parsed)
    db.session.commit()
    return res("CV read", {"candidate": candidate.to_dict(), "filled": filled, "method": "ai", "warning": parsed["warning"]})


def update_candidate_cv(candidate_id, file):
    """Attach / replace the CV of a candidate and fill profile fields that are still blank (without AI)."""
    from app.cloudinary_uploader import upload_file_to_bunny
    from .cv_reader import read_cv, CvError

    candidate = Candidate.query.get(candidate_id)
    if not candidate:
        return res("Candidate not found", {}, 404)
    if not file:
        return res("No file provided", {}, 400)
    data = file.read()
    try:
        parsed = read_cv(data, file.filename, candidate.job_opening)
    except CvError as e:
        return res(str(e), {}, 400)
    file.stream.seek(0)
    url = upload_file_to_bunny(file, "hr", "recruitment/cv", f"cv_{candidate.id}_{int(time.time())}")
    if not url:
        return res("Upload failed", {}, 500)

    candidate.resume_url = url
    filled = fill_from_cv(candidate, parsed)
    db.session.commit()
    return res("CV updated", {"candidate": candidate.to_dict(), "filled": filled,
                              "method": parsed["method"], "warning": parsed["warning"]})


def parse_cv_upload(file, job_opening_id=None, use_ai=False, resume_url=None):
    """Upload a CV for a new candidate: store it and read the form fields from it.
    use_ai: "Read with AI" was pressed; the file comes again with the address it is stored at already."""
    from app.cloudinary_uploader import upload_file_to_bunny
    from .cv_reader import read_cv, CvError

    if not file:
        return res("No file provided", {}, 400)
    data = file.read()
    job = JobOpening.query.get(job_opening_id) if job_opening_id else None
    try:
        parsed = read_cv(data, file.filename, job, use_ai)
    except CvError as e:
        return res(str(e), {}, 400)

    url = resume_url if use_ai else None
    if not url:
        file.stream.seek(0)
        suffix = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
        url = upload_file_to_bunny(file, "hr", "recruitment/cv", f"cv_{int(time.time())}_{suffix}")
    warning = parsed["warning"]
    if not url:
        # still give the read fields back — the CV can be attached later from the candidate
        warning = " ".join(x for x in ["The CV file could not be stored — attach it again from the candidate later.", warning] if x)

    f = parsed["fields"]
    return res("CV read", {
        "resume_url": url,
        "file_name": file.filename,
        "fields": f,
        "method": parsed["method"],
        "warning": warning,
        "duplicates": find_duplicates(f.get("email"), f.get("mobile")),
    })


def check_duplicates(data):
    return res("ok", find_duplicates(data.get("email"), data.get("mobile"), data.get("exclude_id")))


def _first_number(text):
    m = re.search(r"\d+(?:\.\d+)?", str(text or "").replace(",", ""))
    return float(m.group()) if m else None


def next_emp_code():
    """Next code in the EMP-0001 series."""
    rows = db.session.query(Employee.emp_code).filter(Employee.emp_code.op("~")(r"^EMP-\d+$")).all()
    n = max((int(r[0].split("-")[1]) for r in rows), default=0) + 1
    return f"EMP-{n:04d}"


def employee_by_email(candidate):
    if not candidate.email:
        return None
    return (Employee.query.filter_by(work_email=candidate.email).first()
            or Employee.query.filter_by(personal_email=candidate.email).first())


def start_joining(candidate, date_of_joining=None):
    """Candidate joined: create (or find) the employee from the letters and start the onboarding checklist."""
    from app.models.onboarding import OnboardingTask
    from app.modules.hr.letters.service import joining_details
    from app.modules.hr.onboarding.service import init_onboarding

    d = joining_details(candidate)
    joined_on = date_of_joining or d.get("date_of_joining") or date.today()
    if isinstance(joined_on, str):
        joined_on = date.fromisoformat(joined_on[:10])
    emp = employee_by_email(candidate)

    if not emp:
        job = candidate.job_opening
        num = lambda k: d.get(k) or 0  # noqa: E731
        emp = Employee(
            emp_code=next_emp_code(),
            full_name=d.get("name") or candidate.name,
            personal_email=candidate.email,
            personal_mobile=candidate.mobile,
            current_address=d.get("address"),
            designation=d.get("position") or (job.title if job else None),
            department=d.get("department") or (job.department if job else None),
            work_location=d.get("location") or (job.location if job else None),
            employment_type=d.get("employment_type") or (job.job_type if job else None),
            date_of_joining=joined_on,
            ctc_annual=num("ctc_annual") or _first_number(candidate.expected_ctc) or 0,
            basic_monthly=num("basic_monthly"), hra_monthly=num("hra_monthly"),
            special_allowance=num("special_allowance"), other_allowances=num("other_allowances"),
            total_experience=int(_first_number(candidate.total_experience) or 0) or None,
            primary_skills=candidate.skills,
            cv_url=candidate.resume_url,
            employee_status="Active",
        )
        db.session.add(emp)
        db.session.flush()
    for l in candidate.letters:  # the letters now belong to the employee too
        if not l.employee_id:
            l.employee_id = emp.id
    db.session.flush()
    if not OnboardingTask.query.filter_by(employee_id=emp.id).first():
        init_onboarding(emp.id, {})
    return emp


def get_offer_letter_data(candidate_id):
    candidate = Candidate.query.get(candidate_id)
    if not candidate:
        return res("Candidate not found", {}, 404)

    job = candidate.job_opening
    data = candidate.to_dict()
    data["job_title"] = job.title if job else None
    data["department"] = job.department if job else None
    data["job_type"] = job.job_type if job else None
    data["location"] = job.location if job else None
    return res("ok", data)


def get_pipeline_stats(data=None):
    data = data or {}
    job_id = data.get("jobId")

    base = Candidate.query
    if job_id:
        base = base.filter(Candidate.job_opening_id == job_id)
    else:   # stored CVs are not applicants
        base = base.filter(db.not_(Candidate.in_database_sql()))

    counts = dict(
        base.with_entities(Candidate.stage, func.count(Candidate.id)).group_by(Candidate.stage).all()
    )
    stats = {s: counts.get(s, 0) for s in ALL_STAGES}

    # "Reached" funnel: how many candidates ever got to each pipeline stage
    # (current pipeline position, or the stage they were parked / closed at).
    reached = {s: 0 for s in PIPELINE_STAGES}
    rows = base.with_entities(Candidate.stage, Candidate.stage_before_exit).all()
    for stage, before in rows:
        at = stage if stage in PIPELINE_STAGES else before
        if at in PIPELINE_STAGES:
            for s in PIPELINE_STAGES[: PIPELINE_STAGES.index(at) + 1]:
                reached[s] += 1
        else:
            reached["Applied"] += 1

    exit_q = base.filter(Candidate.stage.in_(PARKED_STAGES + CLOSED_STAGES))
    reasons = [
        {"stage": s, "reason": r or "—", "count": n}
        for s, r, n in exit_q.with_entities(Candidate.stage, Candidate.status_reason, func.count(Candidate.id))
        .group_by(Candidate.stage, Candidate.status_reason)
        .order_by(func.count(Candidate.id).desc())
        .all()
    ]
    exit_at = [
        {"stage": s, "at_stage": a or "—", "count": n}
        for s, a, n in exit_q.with_entities(Candidate.stage, Candidate.stage_before_exit, func.count(Candidate.id))
        .group_by(Candidate.stage, Candidate.stage_before_exit)
        .all()
    ]

    soon = date.today() + timedelta(days=7)
    follow_ups = [
        c.to_dict() for c in base.filter(
            Candidate.stage.in_(PARKED_STAGES),
            Candidate.follow_up_date.isnot(None),
            Candidate.follow_up_date <= soon,
        ).order_by(Candidate.follow_up_date.asc()).limit(10).all()
    ]

    iv_q = Interview.query.join(Candidate).filter(
        Interview.status == "Scheduled",
        Interview.scheduled_date >= date.today(),
        Interview.scheduled_date <= date.today() + timedelta(days=7),
    )
    pending_fb_q = Interview.query.join(Candidate).filter(
        Interview.status == "Scheduled", Interview.scheduled_date < date.today(),
    )
    if job_id:
        iv_q = iv_q.filter(Candidate.job_opening_id == job_id)
        pending_fb_q = pending_fb_q.filter(Candidate.job_opening_id == job_id)
    upcoming = [i.to_dict() for i in iv_q.order_by(Interview.scheduled_date, Interview.scheduled_time).limit(10).all()]

    jobs_q = JobOpening.query.filter_by(status="Open")
    open_jobs = jobs_q.all()
    return res("ok", {
        "pipeline": stats,
        "reached": reached,
        "total": sum(stats.values()),
        "database": Candidate.query.filter(Candidate.in_database_sql()).count(),
        "active": sum(stats[s] for s in PIPELINE_STAGES if s != "Joined"),
        "parked": sum(stats[s] for s in PARKED_STAGES),
        "closed": sum(stats[s] for s in CLOSED_STAGES),
        "open_positions": len(open_jobs),
        "open_seats": sum(max((j.openings_count or 0) - sum(1 for c in j.candidates if c.stage == "Joined"), 0) for j in open_jobs),
        "reasons": reasons,
        "exit_at": exit_at,
        "follow_ups": follow_ups,
        "upcoming_interviews": upcoming,
        "pending_feedback": pending_fb_q.count(),
    })


# ─── Interviews ────────────────────────────────────────────────

def get_interviews(data):
    q = Interview.query
    candidate_id = data.get("candidate_id")
    status = data.get("status", "").strip()

    if candidate_id:
        q = q.filter(Interview.candidate_id == candidate_id)
    if status:
        q = q.filter(Interview.status == status)

    interviews = q.order_by(Interview.scheduled_date.desc(), Interview.scheduled_time.desc()).all()
    return res("ok", [i.to_dict() for i in interviews])


def create_interview(data):
    if not data.get("candidate_id"):
        return res("candidate_id is required", {}, 400)
    if not data.get("scheduled_date"):
        return res("Interview date is required", {}, 400)

    candidate = Candidate.query.get(data["candidate_id"])
    if not candidate:
        return res("Candidate not found", {}, 404)
    if candidate.stage in ["Joined", "Offer"] + CLOSED_STAGES:
        return res(f"Cannot schedule interview — candidate is at '{candidate.stage}'.", {}, 400)
    if candidate.stage in PARKED_STAGES:
        return res(f"Candidate is {candidate.stage} — move them back into the pipeline first.", {}, 400)
    if candidate.stage not in ("Shortlisted", "Interview"):
        return res("Shortlist the candidate before scheduling an interview." if candidate.stage != "Selected"
                   else "Candidate is already Selected — move them back to Interview for another round.", {}, 400)

    iv = Interview(
        candidate_id=candidate.id,
        scheduled_date=data.get("scheduled_date"),
        scheduled_time=data.get("scheduled_time") or None,
        round_name=data.get("round_name"),
        mode=data.get("mode") or candidate.interview_mode or "Video Call",
        interviewer=data.get("interviewer"),
        status="Scheduled",
    )
    db.session.add(iv)
    if not candidate.interview_mode and iv.mode in INTERVIEW_MODES:
        candidate.interview_mode = iv.mode

    if candidate.stage == "Shortlisted":
        _apply_move(candidate, "Interview", remarks=f"{iv.round_name or 'Interview'} ({iv.mode}) scheduled for {iv.scheduled_date}",
                    user=_user_name())

    db.session.commit()
    return res("Interview scheduled", iv.to_dict(), 201)


DECISION_TO_STAGE = {"Select": "Selected", "Hold": "On Hold", "Reject": "Rejected"}


def update_interview(iv_id, data):
    """
    Edit / reschedule an interview, or record its result. Recording a decision
    moves the candidate: Select → Selected, Hold → On Hold, Reject → Rejected
    (Hold / Reject need a reason). Advance keeps them at Interview for the next round.
    """
    iv = Interview.query.get(iv_id)
    if not iv:
        return res("Interview not found", {}, 404)
    candidate = iv.candidate

    decision = data.get("decision")
    if decision and decision not in ("Advance", "Select", "Hold", "Reject"):
        return res("Decision must be Advance, Select, Hold or Reject.", {}, 400)
    if decision and data.get("status", iv.status) in ("No Show", "Cancelled"):
        return res("An interview that did not happen can't have a result.", {}, 400)
    past = candidate and candidate.stage in ("Selected", "Offer", "Joined")
    changed = data.get("decision", iv.decision) != iv.decision or data.get("status", iv.status) != iv.status
    if past and iv.decision and changed:
        return res(f"Candidate is already at {candidate.stage}, so this result is locked. "
                   "Move them back to Interview to change it.", {}, 400)
    score = data.get("score")
    if score not in (None, ""):
        try:
            score = int(score)
        except (TypeError, ValueError):
            return res("Score must be a number from 0 to 100.", {}, 400)
        if not 0 <= score <= 100:
            return res("Score must be a number from 0 to 100.", {}, 400)
        data["score"] = score
    elif "score" in data:
        data["score"] = None

    to_stage = DECISION_TO_STAGE.get(decision) if decision != iv.decision else None
    if to_stage and candidate and candidate.stage != to_stage:
        remarks = data.get("remarks") or data.get("feedback")
        err = _check_move(candidate, to_stage, data.get("reason"), remarks, passed_now=decision == "Select")
        if err:
            return res(err, {}, 400)

    for f in ["scheduled_date", "scheduled_time", "round_name", "mode",
              "interviewer", "status", "feedback", "score", "decision"]:
        if f in data:
            setattr(iv, f, data[f] if data[f] != "" else None)
    if decision and iv.status == "Scheduled":
        iv.status = "Completed"

    if to_stage and candidate and candidate.stage != to_stage:
        label = f"{iv.round_name or 'Interview'}: {decision}"
        remark = data.get("remarks") or data.get("feedback") or ""
        _apply_move(candidate, to_stage, data.get("reason"),
                    f"{label}{' — ' + remark if remark else ''}", data.get("follow_up_date"), _user_name())
        if to_stage == "Rejected":
            for other in candidate.interviews:
                if other.id != iv.id and other.status == "Scheduled":
                    other.status = "Cancelled"
        if to_stage == "Selected":     # rounds that are left are skipped
            for other in candidate.interviews:
                if other.id != iv.id and other.status == "Scheduled":
                    other.status = "Cancelled"
                    other.feedback = f"Round skipped: selected in {iv.round_name or 'an earlier interview'}"

    db.session.commit()
    return res("Interview updated", {**iv.to_dict(), "candidate": candidate.to_dict() if candidate else None})

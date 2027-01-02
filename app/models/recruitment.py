import json
import os
import re
from datetime import datetime, timedelta, timezone

from app.utils.date_utils import created_ts_db
from app.extensions import db


# ─── Candidate flow ──────────────────────────────────────────────
# A candidate moves forward through PIPELINE_STAGES. Before Joined they can be
# parked (On Hold / Waitlisted — can resume) or closed (Rejected / Withdrawn /
# Offer Declined — can be reopened with remarks). Parking or closing needs a
# reason from REASONS, and stage_before_exit keeps the pipeline stage they were
# at, so "Rejected at Interview — Failed technical round" is always known.
PIPELINE_STAGES = ["Applied", "Screening", "Shortlisted", "Interview", "Selected", "Offer", "Joined"]
PARKED_STAGES = ["On Hold", "Waitlisted"]
CLOSED_STAGES = ["Rejected", "Withdrawn", "Offer Declined"]
ALL_STAGES = PIPELINE_STAGES + PARKED_STAGES + CLOSED_STAGES
INTERVIEW_MODES = ["Phone", "Video Call", "In-Person"]

REASONS = {
    "Rejected": [
        "Skills / experience mismatch",
        "Failed technical round",
        "Failed HR round",
        "Salary expectation too high",
        "Notice period too long",
        "Location / relocation issue",
        "Communication skills",
        "Background / reference check failed",
        "Position filled by another candidate",
        "Duplicate application",
        "Other",
    ],
    "On Hold": [
        "Position on hold",
        "Awaiting management approval",
        "Budget not approved",
        "Candidate asked for time",
        "Awaiting documents",
        "Other",
    ],
    "Waitlisted": [
        "Good fit — no open position now",
        "Backup for current offer",
        "Suitable for another role / project",
        "Other",
    ],
    "Withdrawn": [
        "Accepted another offer",
        "Not interested any more",
        "Salary not acceptable",
        "Location not acceptable",
        "Not reachable",
        "Other",
    ],
    "Offer Declined": [
        "Accepted another offer",
        "Counter offer from current employer",
        "Salary not acceptable",
        "Location not acceptable",
        "Personal reasons",
        "Did not join on date (no-show)",
        "Other",
    ],
}


def stage_group(stage):
    if stage in PARKED_STAGES:
        return "parked"
    if stage in CLOSED_STAGES:
        return "closed"
    return "pipeline"


JOB_STATUSES = ["Draft", "Open", "On Hold", "Closed"]


def today_ist():
    return datetime.now(timezone(timedelta(hours=5, minutes=30))).date()


def website_base_url():
    return (os.getenv("WEBSITE_BASE_URL") or "https://www.dishaanhitech.com").rstrip("/")


class JobOpening(db.Model):
    __tablename__ = "job_openings"

    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(150), nullable=False)
    department = db.Column(db.String(100))
    location = db.Column(db.String(100))
    openings_count = db.Column(db.Integer, default=1)
    experience_required = db.Column(db.String(50))
    job_type = db.Column(db.String(30))        # Full-time, Contract, Intern
    status = db.Column(db.String(20), default="Open")  # one of JOB_STATUSES
    description = db.Column(db.Text)
    salary_band = db.Column(db.String(100))
    deadline = db.Column(db.Date)
    requirements = db.Column(db.Text)
    # optional task for applicants; the answer comes with the website application
    assessment = db.Column(db.Text)
    assessment_required = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    # website careers page (app/modules/hr/careers)
    show_on_website = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    show_salary = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    raised_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime, server_default=db.func.now())

    candidates = db.relationship("Candidate", backref="job_opening", lazy=True)

    @property
    def website_live(self):
        """Shown on the website now: switched on, Open, and the deadline day not over."""
        return bool(self.show_on_website and self.status == "Open"
                    and (not self.deadline or self.deadline >= today_ist()))

    @property
    def website_slug(self):
        # the id at the end finds the vacancy, so a changed title keeps old links working
        words = re.sub(r"[^a-z0-9]+", "-", (self.title or "").lower()).strip("-")[:80].strip("-")
        return f"{words}-{self.id}" if words else str(self.id)

    @property
    def website_url(self):
        return f"{website_base_url()}/careers/{self.website_slug}"

    def to_public_dict(self):
        """What the website may show. Nothing internal (counts, status) goes in here."""
        from app.modules.hr.recruitment.rich_text import to_html
        return {
            "id": self.id,
            "slug": self.website_slug,
            "title": self.title,
            "department": self.department,
            "location": self.location,
            "type": self.job_type,
            "experience": self.experience_required,
            "description": to_html(self.description),
            "requirements": to_html(self.requirements),
            "assessment": to_html(self.assessment),
            "assessment_required": bool(self.assessment and self.assessment_required),
            "salary": self.salary_band if self.show_salary else None,
            "deadline": str(self.deadline) if self.deadline else None,
        }

    def to_dict(self):
        from app.modules.hr.recruitment.rich_text import to_html
        joined = sum(1 for c in self.candidates if c.stage == "Joined")
        return {
            "id": self.id,
            "title": self.title,
            "department": self.department,
            "location": self.location,
            "openings_count": self.openings_count,
            "experience_required": self.experience_required,
            "job_type": self.job_type,
            "status": self.status,
            "description": to_html(self.description),
            "applied_count": len(self.candidates),
            "in_progress_count": sum(
                1 for c in self.candidates if c.stage in PIPELINE_STAGES and c.stage != "Joined"
            ),
            "joined_count": joined,
            "remaining_count": max((self.openings_count or 0) - joined, 0),
            "salary_band": self.salary_band,
            "deadline": str(self.deadline) if self.deadline else None,
            "requirements": to_html(self.requirements),
            "assessment": to_html(self.assessment),
            "assessment_required": bool(self.assessment_required),
            "show_on_website": bool(self.show_on_website),
            "show_salary": bool(self.show_salary),
            "website_live": self.website_live,
            "website_url": self.website_url if self.website_live else None,
            "created_at": created_ts_db(self.created_at),
            "createdTs": created_ts_db(self.created_at),
        }


class Candidate(db.Model):
    __tablename__ = "candidates"

    id = db.Column(db.Integer, primary_key=True)
    # empty = kept in the candidate database, not applied for any vacancy yet
    job_opening_id = db.Column(db.Integer, db.ForeignKey("job_openings.id"))
    designation = db.Column(db.String(150))   # the post they are for; current_designation is their job now
    name = db.Column(db.String(150), nullable=False)
    email = db.Column(db.String(120))
    mobile = db.Column(db.String(20))
    resume_url = db.Column(db.String(500))
    stage = db.Column(db.String(30), default="Applied")  # one of ALL_STAGES
    applied_date = db.Column(db.Date)
    notes = db.Column(db.Text)
    current_ctc = db.Column(db.String(50))
    expected_ctc = db.Column(db.String(50))
    notice_period = db.Column(db.String(30))
    source = db.Column(db.String(50))   # LinkedIn, Referral, Job Portal, Walk-in
    offer_letter_generated = db.Column(db.Boolean, default=False)
    appointment_letter_generated = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, server_default=db.func.now())

    # parked / closed: where they were, why, and when to look again
    stage_before_exit = db.Column(db.String(30))
    status_reason = db.Column(db.String(150))
    status_remarks = db.Column(db.Text)
    follow_up_date = db.Column(db.Date)
    stage_changed_at = db.Column(db.DateTime)
    # how the candidate will be interviewed, decided when they clear screening
    interview_mode = db.Column(db.String(30))

    # profile (typed by hand or read from the CV)
    current_location = db.Column(db.String(120))
    current_company = db.Column(db.String(150))
    current_designation = db.Column(db.String(150))
    total_experience = db.Column(db.String(30))
    skills = db.Column(db.Text)            # comma separated
    education = db.Column(db.Text)
    cv_summary = db.Column(db.Text)
    cv_parsed = db.Column(db.Text)         # JSON of what the CV reader returned
    match_score = db.Column(db.Integer)    # 0-100 fit against the vacancy, from the CV reader
    match_notes = db.Column(db.Text)
    created_by = db.Column(db.String(100))
    assessment_answer = db.Column(db.Text)
    # website applicants (app/modules/hr/careers/tracking.py)
    application_no = db.Column(db.String(20), unique=True, index=True)
    track_key = db.Column(db.String(64), unique=True, index=True)

    @property
    def in_database(self):
        """Only a stored CV: no vacancy, so outside the pipeline until HR tags one."""
        return self.job_opening_id is None and self.stage == "Applied"

    @classmethod
    def in_database_sql(cls):
        return db.and_(cls.job_opening_id.is_(None), cls.stage == "Applied")

    @property
    def track_url(self):
        return f"{website_base_url()}/careers/track/{self.track_key}" if self.track_key else None

    def to_dict(self):
        job = self.job_opening
        return {
            "id": self.id,
            "job_opening_id": self.job_opening_id,
            "in_database": self.in_database,
            "designation": self.designation,
            "job_title": job.title if job else None,
            "department": job.department if job else None,
            "location": job.location if job else None,
            "name": self.name,
            "email": self.email,
            "mobile": self.mobile,
            "resume_url": self.resume_url,
            "stage": self.stage,
            "stage_group": stage_group(self.stage),
            "stage_before_exit": self.stage_before_exit,
            "status_reason": self.status_reason,
            "status_remarks": self.status_remarks,
            "follow_up_date": str(self.follow_up_date) if self.follow_up_date else None,
            "stage_changed_at": created_ts_db(self.stage_changed_at),
            "interview_mode": self.interview_mode,
            "current_location": self.current_location,
            "current_company": self.current_company,
            "current_designation": self.current_designation,
            "total_experience": self.total_experience,
            "skills": self.skills,
            "education": self.education,
            "cv_summary": self.cv_summary,
            "match_score": self.match_score,
            "match_notes": self.match_notes,
            "created_by": self.created_by,
            "interview_count": len(self.interviews or []),
            "applied_date": str(self.applied_date) if self.applied_date else None,
            "notes": self.notes,
            "assessment_answer": self.assessment_answer,
            "application_no": self.application_no,
            "current_ctc": self.current_ctc,
            "expected_ctc": self.expected_ctc,
            "notice_period": self.notice_period,
            "source": self.source,
            "offer_letter_generated": self.offer_letter_generated or False,
            "appointment_letter_generated": self.appointment_letter_generated or False,
            "created_at": created_ts_db(self.created_at),
            "createdTs": created_ts_db(self.created_at),
        }


class Interview(db.Model):
    __tablename__ = "interviews"

    id = db.Column(db.Integer, primary_key=True)
    candidate_id = db.Column(db.Integer, db.ForeignKey("candidates.id"), nullable=False)
    scheduled_date = db.Column(db.Date)
    scheduled_time = db.Column(db.String(20))
    round_name = db.Column(db.String(100))
    mode = db.Column(db.String(30), default="Video Call")  # Video Call, In-Person, Phone
    interviewer = db.Column(db.String(200))
    status = db.Column(db.String(20), default="Scheduled")  # Scheduled, Completed, Cancelled, No Show
    score = db.Column(db.Integer)
    feedback = db.Column(db.Text)
    decision = db.Column(db.String(20))  # Advance, Select, Hold, Reject
    created_at = db.Column(db.DateTime, server_default=db.func.now())

    candidate = db.relationship("Candidate", backref="interviews", lazy=True)

    def to_dict(self):
        c = self.candidate
        return {
            "id": self.id,
            "candidate_id": self.candidate_id,
            "candidate_name": c.name if c else None,
            "candidate_stage": c.stage if c else None,
            "job_title": c.job_opening.title if c and c.job_opening else None,
            "scheduled_date": str(self.scheduled_date) if self.scheduled_date else None,
            "scheduled_time": self.scheduled_time,
            "round_name": self.round_name,
            "mode": self.mode,
            "interviewer": self.interviewer,
            "status": self.status,
            "score": self.score,
            "feedback": self.feedback,
            "decision": self.decision,
            "created_at": created_ts_db(self.created_at),
            "createdTs": created_ts_db(self.created_at),
        }


class CandidateStageHistory(db.Model):
    __tablename__ = "candidate_stage_history"

    id = db.Column(db.Integer, primary_key=True)
    candidate_id = db.Column(
        db.Integer, db.ForeignKey("candidates.id", ondelete="CASCADE"), nullable=False, index=True
    )
    from_stage = db.Column(db.String(30))
    to_stage = db.Column(db.String(30), nullable=False)
    reason = db.Column(db.String(150))
    remarks = db.Column(db.Text)
    changed_by = db.Column(db.String(100))
    changed_at = db.Column(db.DateTime, server_default=db.func.now())

    candidate = db.relationship(
        "Candidate",
        backref=db.backref(
            "stage_history", lazy=True, cascade="all, delete-orphan",
            order_by="CandidateStageHistory.id",
        ),
    )

    def to_dict(self):
        return {
            "id": self.id,
            "candidate_id": self.candidate_id,
            "from_stage": self.from_stage,
            "to_stage": self.to_stage,
            "reason": self.reason,
            "remarks": self.remarks,
            "changed_by": self.changed_by,
            "changed_at": created_ts_db(self.changed_at),
        }


def parsed_json(text):
    try:
        return json.loads(text) if text else None
    except (TypeError, ValueError):
        return None

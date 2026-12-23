"""Vacancies shown on the website, and applications sent from it.

An application becomes a candidate at Applied (source "Company Website"). The CV is
read in the background, so the applicant doesn't wait for it.
"""
import hashlib
import io
import logging
import re
import secrets
import zipfile

from sqlalchemy import func, text

from app.extensions import db
from app.models.recruitment import Candidate, CandidateStageHistory, JobOpening, today_ist
from app.modules.hr.recruitment.cv_reader import MAX_CV_BYTES, CvError, check_file
from app.modules.hr.recruitment.service import _mobile_key, fill_from_cv, find_duplicates
from app.response import res
from app.utils.background import run_in_background
from app.utils.runtime_store import hit_rate
from .tracking import ensure_application_no, send_receipt

log = logging.getLogger(__name__)

MAX_REQUEST_BYTES = MAX_CV_BYTES + 256 * 1024   # the CV plus the form fields
MAX_UNZIPPED_BYTES = 60 * 1024 * 1024
SOURCE = "Company Website"
RECRUITMENT_PATH = "/hr-management/employee/recruitment"
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]{2,}")

# the same answer for a first and a repeat application, so nobody can find out who has applied
RECEIVED = ("Application received. We are emailing your application ID and tracking link. "
            "If you had already applied for this job, your first application stays active.")

HOUR = 3600
PER_IP = 10          # applications an hour (offices and mobile networks share an address)
PER_EMAIL = 5
ALL_TOGETHER = 200


def list_public_jobs():
    jobs = (JobOpening.query
            .filter(JobOpening.show_on_website.is_(True), JobOpening.status == "Open")
            .order_by(JobOpening.created_at.desc(), JobOpening.id.desc()).all())
    return res("ok", [j.to_public_dict() for j in jobs if j.website_live])


def _check_cv(data, filename):
    ext = check_file(data, filename)
    if ext == "pdf":
        ok = b"%PDF-" in data[:1024]
    elif ext == "docx":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                ok = ("word/document.xml" in z.namelist()
                      and sum(i.file_size for i in z.infolist()) <= MAX_UNZIPPED_BYTES)
        except (zipfile.BadZipFile, ValueError):
            ok = False
    else:
        raise CvError("Upload your CV as a PDF or DOCX file.")
    if not ok:
        raise CvError("This file can't be opened. Save your CV again as PDF or DOCX and upload it.")


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()[:40]


def _too_many(ip, email):
    checks = [(f"careers:email:{digest(email)}", PER_EMAIL)]
    if ip:
        checks.append((f"careers:ip:{digest(ip)}", PER_IP))
    checks.append(("careers:all", ALL_TOGETHER))
    return any(not hit_rate(key, limit, HOUR)[0] for key, limit in checks)


def _earlier_application(job_id, name, email, mobile):
    """The candidate who applied before for this job: same email, or same mobile and name (a family can share one phone)."""
    same_job = Candidate.query.filter(Candidate.job_opening_id == job_id)
    found = same_job.filter(func.lower(Candidate.email) == email.lower()).first()
    if found:
        return found
    key = _mobile_key(mobile)
    return same_job.filter(
        func.regexp_replace(Candidate.mobile, r"\D", "", "g").like(f"%{key}"),
        func.lower(Candidate.name) == name.lower(),
    ).first()


def apply_for_job(job_id, form, file, ip=""):
    from app.cloudinary_uploader import delete_file_from_storage, upload_file_to_bunny

    job = JobOpening.query.get(job_id)
    if not job or not job.website_live:
        return res("This job is no longer open for applications.", {}, 404)

    name = " ".join((form.get("name") or "").split())
    email = (form.get("email") or "").strip()
    phone = (form.get("phone") or "").strip()
    cover = (form.get("cover_letter") or "").strip()
    answer = (form.get("assessment_answer") or "").strip() if job.assessment else ""
    digits = re.sub(r"\D", "", phone)

    # the name goes into the notification email, so no markup or links in it
    if not name or len(name) > 150 or re.search(r"[<>/\\@]", name):
        return res("Enter your full name.", {}, 400)
    if len(email) > 120 or not EMAIL_RE.fullmatch(email):
        return res("Enter a valid email address.", {}, 400)
    if not 10 <= len(digits) <= 15 or len(phone) > 20 or not re.fullmatch(r"[+\d\s().-]+", phone):
        return res("Enter a valid phone number.", {}, 400)
    if len(cover) > 5000:
        return res("The cover letter is too long (5,000 characters at most).", {}, 400)
    if job.assessment and job.assessment_required and not answer:
        return res("Answer the assessment to apply for this job.", {}, 400)
    if len(answer) > 5000:
        return res("The assessment answer is too long (5,000 characters at most).", {}, 400)
    if form.get("consent") != "yes":
        return res("Please agree to the use of your details for recruitment.", {}, 400)
    if not file:
        return res("Attach your CV.", {}, 400)
    data = file.read()
    try:
        _check_cv(data, file.filename)
    except CvError as e:
        return res(str(e), {}, 400)
    if _too_many(ip, email.lower()):
        return res("Too many applications just now. Please try again in an hour.", {}, 429)

    # one at a time per vacancy, so a double click can't add the person twice
    db.session.execute(text("SELECT pg_advisory_xact_lock(:a, :b)"), {"a": 727301, "b": job.id})
    earlier_one = _earlier_application(job.id, name, email, phone)
    if earlier_one:
        # the receipt goes again, always to the address of the first application
        ensure_application_no(earlier_one)
        earlier_id = earlier_one.id
        db.session.commit()
        run_in_background(send_receipt, earlier_id)
        return res(RECEIVED, {}, 201)

    file.stream.seek(0)
    url = upload_file_to_bunny(file, "hr", "recruitment/cv", f"cv_web_{secrets.token_hex(16)}")
    if not url:
        db.session.rollback()
        return res("Your application could not be saved just now. Please try again later.", {}, 503)

    try:
        earlier = len(find_duplicates(email, phone))
        candidate = Candidate(
            job_opening_id=job.id, name=name, email=email, mobile=phone, resume_url=url,
            stage="Applied", applied_date=today_ist(), source=SOURCE, notes=cover or None, assessment_answer=answer or None,
            created_by="Website", stage_changed_at=func.now(),
        )
        ensure_application_no(candidate)
        db.session.add(candidate)
        db.session.flush()
        remark = "Applied on the website, agreed to use of details for recruitment"
        if earlier:
            remark += f" — {earlier} earlier application(s) with the same email / mobile"
        db.session.add(CandidateStageHistory(
            candidate_id=candidate.id, to_stage="Applied", remarks=remark, changed_by="Website"))
        candidate_id = candidate.id
        db.session.commit()
    except Exception:
        db.session.rollback()
        delete_file_from_storage(url)
        log.exception("Website application could not be saved")
        return res("Your application could not be saved just now. Please try again later.", {}, 503)

    run_in_background(send_receipt, candidate_id)
    run_in_background(after_apply, candidate_id, data, file.filename)
    return res(RECEIVED, {}, 201)


def after_apply(candidate_id, data, filename):
    """Tell HR, then fill the profile from the CV."""
    from app.modules.hr.recruitment.cv_reader import read_cv
    from app.modules.hr.timeoff.common import notify

    candidate = Candidate.query.get(candidate_id)
    if not candidate:
        return
    job = candidate.job_opening
    try:
        users = recruitment_editors()
        if not users:
            log.warning("Website application %s: nobody has recruitment.EDIT to notify", candidate_id)
        notify(users, title="New job application",
               body=f"{candidate.name} applied for {job.title} on the website.",
               link_path=RECRUITMENT_PATH, kind="hr_recruitment",
               email_rows=[("Name", candidate.name), ("Vacancy", job.title),
                           ("Location", job.location)])
    except Exception:
        db.session.rollback()
        log.exception("Website application %s: HR was not notified", candidate_id)

    candidate = Candidate.query.get(candidate_id)
    job = candidate.job_opening
    db.session.expunge(job)
    db.session.rollback()           # don't hold a database connection while the CV is being read
    parsed = read_cv(data, filename, job)
    candidate = Candidate.query.get(candidate_id)   # fresh: HR may have edited it meanwhile
    if not candidate:
        return
    fill_from_cv(candidate, parsed)
    db.session.commit()


def recruitment_editors():
    """Active users holding recruitment.EDIT in any project: through their designation or
    given to them alone (the same two sources as get_user_permissions)."""
    from app.models.feature_page import FeaturePage
    from app.models.permission_action import PermissionAction
    from app.models.project_designation_permission import ProjectDesignationPermission as DesigPerm
    from app.models.project_role import ProjectUserRole
    from app.models.project_user_permission import ProjectUserPermission as UserPerm
    from app.models.user import User

    roles = (db.session.query(ProjectUserRole.user_id)
             .join(User, User.id == ProjectUserRole.user_id).filter(User.is_active.isnot(False)))
    by_designation = roles.join(
        DesigPerm, (DesigPerm.project_id == ProjectUserRole.project_id)
        & (DesigPerm.designation_id == ProjectUserRole.designation_id)
        & (DesigPerm.team_id == ProjectUserRole.team_id))
    by_user = roles.join(UserPerm, UserPerm.project_user_role_id == ProjectUserRole.id)
    out = set()
    for q, perm in ((by_designation, DesigPerm), (by_user, UserPerm)):
        out |= {u for (u,) in (
            q.join(FeaturePage, FeaturePage.id == perm.page_id)
            .join(PermissionAction, PermissionAction.id == perm.action_id)
            .filter(FeaturePage.page_code == "recruitment", PermissionAction.action_name == "EDIT",
                    perm.allowed.is_(True)))}
    return sorted(out)

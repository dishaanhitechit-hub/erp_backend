"""Application number, receipt email and the applicant's own view of where they stand.

The view never carries HR's reasons, remarks, scores or names.
"""
import re
import secrets
from html import escape

from sqlalchemy import func

from app.extensions import db
from app.models.recruitment import Candidate, PIPELINE_STAGES, today_ist
from app.response import res
from app.utils.date_utils import created_ts_db
from app.utils.email_service import send_email
from app.utils.runtime_store import hit_rate

LETTERS = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"   # no 0/O, 1/I/L
COMPANY = "Dishaan Hi-tech (India) Pvt. Ltd."

# stage → what the applicant reads: step name, and the message while they are at it
STEPS = {
    "Applied": ("Application received", "We have your application. Our HR team will look at it soon."),
    "Screening": ("CV review", "Our HR team is reviewing your CV."),
    "Shortlisted": ("Shortlisted", "Good news! You are shortlisted. We will contact you about the interview."),
    "Interview": ("Interview", "You are in the interview stage. HR will share the details with you."),
    "Selected": ("Selected", "Congratulations! You are selected. HR will contact you about the offer."),
    "Offer": ("Offer", "Your offer is in progress. HR will contact you with the details."),
    "Joined": ("Joined", f"Welcome to {COMPANY}!"),
}
OUTSIDE = {
    "On Hold": ("paused", "On hold", "Your application is on hold for now. We will contact you when it moves ahead."),
    "Waitlisted": ("paused", "On the waiting list", "You are on our waiting list. We will contact you if a place opens."),
    "Rejected": ("closed", "Not selected this time",
                 "Thank you for your time and interest. We are not moving ahead with this application, "
                 "but you are welcome to apply for other openings."),
    "Withdrawn": ("closed", "Application withdrawn", "This application is closed because it was withdrawn."),
    "Offer Declined": ("closed", "Offer declined", "This application is closed because the offer was not taken up."),
}


def ensure_application_no(candidate):
    """Give the candidate a number and a private link, once. The caller commits."""
    if not candidate.application_no:
        while True:
            no = f"DHT-{today_ist():%y}-" + "".join(secrets.choice(LETTERS) for _ in range(6))
            if not Candidate.query.filter_by(application_no=no).first():
                break
        candidate.application_no = no
    if not candidate.track_key:
        candidate.track_key = secrets.token_urlsafe(24)


def public_status(c):
    outside = OUTSIDE.get(c.stage)
    at = c.stage_before_exit if outside else c.stage
    index = PIPELINE_STAGES.index(at) if at in PIPELINE_STAGES else 0
    dates = {h.to_stage: created_ts_db(h.changed_at) for h in c.stage_history}
    steps = []
    for i, stage in enumerate(PIPELINE_STAGES):
        done = i < index or stage == "Joined" == c.stage
        steps.append({
            "name": STEPS[stage][0],
            "state": "done" if done else "current" if i == index else "next",
            "date": dates.get(stage) if i <= index else None,
        })
    state, title, message = outside or ("active", *STEPS[PIPELINE_STAGES[index]])
    job = c.job_opening
    return {
        "application_no": c.application_no,
        "name": c.name,
        "job_title": job.title if job else None,
        "location": job.location if job else None,
        "applied_date": str(c.applied_date) if c.applied_date else None,
        "updated_at": created_ts_db(c.stage_changed_at),
        "state": state, "title": title, "message": message, "steps": steps,
    }


def by_key(key):
    c = Candidate.query.filter_by(track_key=key).first() if 20 <= len(key or "") <= 64 else None
    return res("ok", public_status(c)) if c else res("Application not found.", {}, 404)


def find(data, ip=""):
    """Application number + email → the private key of the tracking page."""
    from .service import HOUR, digest

    no = re.sub(r"\s", "", str(data.get("application_no") or "")).upper()[:20]
    email = str(data.get("email") or "").strip().lower()[:120]
    if not no or not email:
        return res("Enter your application ID and email.", {}, 400)
    checks = [(f"careers:find:{digest(email)}", 10)] + ([(f"careers:findip:{digest(ip)}", 30)] if ip else [])
    if any(not hit_rate(k, limit, HOUR)[0] for k, limit in checks):
        return res("Too many tries. Please try again in an hour.", {}, 429)
    c = Candidate.query.filter(Candidate.application_no == no, func.lower(Candidate.email) == email).first()
    if not c or not c.track_key:
        return res("No application matches this ID and email.", {}, 404)
    return res("ok", {"key": c.track_key})


def send_receipt(candidate_id):
    c = Candidate.query.get(candidate_id)
    if not c or not c.email or not c.application_no:
        return False
    job, email, no, link = c.job_opening, c.email, c.application_no, c.track_url
    rows = [("Application ID", no), ("Position", job.title), ("Location", job.location),
            ("Applied on", f"{c.applied_date:%d %b %Y}" if c.applied_date else None)]
    cell = "padding:8px 12px;border:1px solid #dde3e8;font-size:14px"
    table = "".join(f"<tr><td style='{cell};background:#f4f7f9;color:#5b6770'>{k}</td>"
                    f"<td style='{cell}'><b>{escape(v)}</b></td></tr>" for k, v in rows if v)
    html = f"""<div style="background:#f4f5f7;padding:24px 12px;font-family:Arial,Helvetica,sans-serif;color:#212529">
<div style="max-width:560px;margin:0 auto;background:#ffffff;border-radius:6px;overflow:hidden">
<div style="background:#022C42;color:#ffffff;padding:18px 24px;font-size:17px;font-weight:bold">{COMPANY}</div>
<div style="padding:24px;font-size:15px;line-height:1.6">
<p style="margin:0 0 14px">Dear {escape(c.name)},</p>
<p style="margin:0 0 14px">Greetings from Dishaan Hi-tech! Thank you for your interest in working with us.
We have received your application.</p>
<table style="border-collapse:collapse;width:100%;margin:0 0 20px">{table}</table>
<p style="margin:0 0 20px">You can see every stage of your application here:</p>
<p style="margin:0 0 20px"><a href="{escape(link)}" style="background:#ED8B00;color:#ffffff;text-decoration:none;padding:12px 22px;border-radius:4px;display:inline-block;font-weight:bold">Track my application</a></p>
<p style="margin:0 0 14px;font-size:13px;color:#5b6770">If the button does not open, copy this link:<br><span style="word-break:break-all">{escape(link)}</span></p>
<p style="margin:0 0 14px">This link is private to you, so please don't share it. Our HR team will contact you if your profile matches the role.</p>
<p style="margin:0">Wishing you all the best,<br><b>HR Team</b><br>{COMPANY}</p>
</div></div>
<p style="max-width:560px;margin:12px auto 0;font-size:12px;color:#7a858d;text-align:center">You got this email because this address was used to apply for a job on our website. If it wasn't you, please ignore it.</p>
</div>"""
    title = " ".join(job.title.split())
    db.session.rollback()   # don't hold a database connection while the mail server answers
    return send_email([email], f"Application received: {title} ({no})", html)

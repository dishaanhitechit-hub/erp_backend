"""Careers API for the company website (server to server, shared secret, no login)."""
import hmac
import os
from functools import wraps

from flask import Blueprint, request

from app.response import res
from . import tracking
from .service import MAX_REQUEST_BYTES, apply_for_job, list_public_jobs

careers_bp = Blueprint("careers", __name__)


def website_only(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        secret = (os.getenv("CAREERS_API_SECRET") or "").strip()
        given = request.headers.get("X-Careers-Secret", "")
        if len(secret) < 32 or not hmac.compare_digest(given.encode(), secret.encode()):
            return res("Not allowed.", {}, 403)
        return fn(*a, **kw)
    return wrapper


@careers_bp.route("/jobs", methods=["GET"])
@website_only
def api_public_jobs():
    return list_public_jobs()


@careers_bp.route("/news", methods=["GET"])
@website_only
def api_website_news():
    from app.modules.hr.notices.service import website_news
    return website_news()


@careers_bp.route("/jobs/<int:job_id>/apply", methods=["POST"])
@website_only
def api_apply(job_id):
    # checked before request.form / request.files, which read the whole body
    if not request.content_length or request.content_length > MAX_REQUEST_BYTES:
        return res("The CV is larger than 10 MB.", {}, 413)
    return apply_for_job(job_id, request.form, request.files.get("file"),
                         request.headers.get("X-Applicant-Ip", "").strip()[:60])


@careers_bp.route("/applications/<key>", methods=["GET"])
@website_only
def api_track(key):
    return tracking.by_key(key)


@careers_bp.route("/applications/find", methods=["POST"])
@website_only
def api_find_application():
    return tracking.find(request.get_json(silent=True) or {},
                         request.headers.get("X-Applicant-Ip", "").strip()[:60])

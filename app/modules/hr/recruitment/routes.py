from flask import Blueprint, request
from flask_jwt_extended import jwt_required
from app.middleware.permission_middleware import page_permission
from app.response import res
from .service import (
    get_job_openings, upload_job_picture, create_job_opening, update_job_opening,
    get_candidates, create_candidate, update_candidate, move_stage,
    get_candidate_detail, parse_cv_upload, update_candidate_cv, read_candidate_cv, check_duplicates,
    get_meta, get_pipeline_stats, get_offer_letter_data,
    get_interviews, create_interview, update_interview,
)

recruitment_bp = Blueprint("recruitment", __name__)


@recruitment_bp.route("/jobs", methods=["GET"])
@jwt_required()
@page_permission("recruitment", "VIEW")
def api_list_jobs():
    data = {
        "search": request.args.get("search", ""),
        "status": request.args.get("status", ""),
        "department": request.args.get("department", ""),
    }
    return get_job_openings(data)


@recruitment_bp.route("/jobs", methods=["POST"])
@jwt_required()
@page_permission("recruitment", "EDIT")
def api_create_job():
    return create_job_opening(request.get_json() or {})


@recruitment_bp.route("/jobs/<int:job_id>", methods=["PUT"])
@jwt_required()
@page_permission("recruitment", "EDIT")
def api_update_job(job_id):
    return update_job_opening(job_id, request.get_json() or {})


@recruitment_bp.route("/jobs/pictures", methods=["POST"])
@jwt_required()
@page_permission("recruitment", "EDIT")
def api_job_picture():
    if (request.content_length or 0) > 6 * 1024 * 1024:   # before the body is read
        return res("The picture is larger than 5 MB.", {}, 413)
    return upload_job_picture(request.files.get("file"))


@recruitment_bp.route("/candidates", methods=["GET"])
@jwt_required()
@page_permission("recruitment", "VIEW")
def api_list_candidates():
    data = {
        "jobId": request.args.get("jobId"),
        "stage": request.args.get("stage", ""),
        "group": request.args.get("group", ""),
        "reason": request.args.get("reason", ""),
        "search": request.args.get("search", ""),
    }
    return get_candidates(data)


@recruitment_bp.route("/meta", methods=["GET"])
@jwt_required()
@page_permission("recruitment", "VIEW")
def api_meta():
    return get_meta()


@recruitment_bp.route("/candidates/<int:candidate_id>", methods=["GET"])
@jwt_required()
@page_permission("recruitment", "VIEW")
def api_candidate_detail(candidate_id):
    return get_candidate_detail(candidate_id)


@recruitment_bp.route("/candidates/parse-cv", methods=["POST"])
@jwt_required()
@page_permission("recruitment", "EDIT", hr=True)
def api_parse_cv():
    """Form: file, job_opening_id. ai=1 and resume_url: "Read with AI" was pressed for a file that is stored."""
    return parse_cv_upload(request.files.get("file"), request.form.get("job_opening_id") or None,
                           request.form.get("ai") == "1", request.form.get("resume_url") or None)


@recruitment_bp.route("/candidates/<int:candidate_id>/cv", methods=["POST"])
@jwt_required()
@page_permission("recruitment", "EDIT", hr=True)
def api_candidate_cv(candidate_id):
    return update_candidate_cv(candidate_id, request.files.get("file"))


@recruitment_bp.route("/candidates/<int:candidate_id>/cv/read", methods=["POST"])
@jwt_required()
@page_permission("recruitment", "EDIT", hr=True)
def api_candidate_cv_read(candidate_id):
    return read_candidate_cv(candidate_id)


@recruitment_bp.route("/candidates/check-duplicates", methods=["POST"])
@jwt_required()
@page_permission("recruitment", "VIEW", hr=True)
def api_check_duplicates():
    return check_duplicates(request.get_json() or {})


@recruitment_bp.route("/candidates/<int:candidate_id>/move", methods=["POST"])
@jwt_required()
@page_permission("recruitment", "EDIT", hr=True)
def api_move_candidate(candidate_id):
    return move_stage(candidate_id, request.get_json() or {})


@recruitment_bp.route("/candidates", methods=["POST"])
@jwt_required()
@page_permission("recruitment", "EDIT", hr=True)
def api_create_candidate():
    return create_candidate(request.get_json() or {})


@recruitment_bp.route("/candidates/bulk", methods=["POST"])
@jwt_required()
@page_permission("recruitment", "EDIT", hr=True)
def api_bulk_candidates():
    from .bulk import bulk_candidates
    return bulk_candidates(request.get_json() or {})


@recruitment_bp.route("/candidates/<int:candidate_id>", methods=["PUT"])
@jwt_required()
@page_permission("recruitment", "EDIT", hr=True)
def api_update_candidate(candidate_id):
    return update_candidate(candidate_id, request.get_json() or {})


@recruitment_bp.route("/stats", methods=["GET"])
@jwt_required()
@page_permission("recruitment", "VIEW")
def api_pipeline_stats():
    return get_pipeline_stats({"jobId": request.args.get("jobId")})


@recruitment_bp.route("/offer-letter/<int:candidate_id>", methods=["GET"])
@jwt_required()
@page_permission("offer_letter", "VIEW")
def api_offer_letter_data(candidate_id):
    return get_offer_letter_data(candidate_id)


@recruitment_bp.route("/interviews", methods=["GET"])
@jwt_required()
@page_permission("recruitment", "VIEW")
def api_list_interviews():
    data = {
        "candidate_id": request.args.get("candidate_id"),
        "status": request.args.get("status", ""),
    }
    return get_interviews(data)


@recruitment_bp.route("/interviews", methods=["POST"])
@jwt_required()
@page_permission("recruitment", "EDIT", hr=True)
def api_create_interview():
    return create_interview(request.get_json() or {})


@recruitment_bp.route("/interviews/<int:iv_id>", methods=["PUT"])
@jwt_required()
@page_permission("recruitment", "EDIT", hr=True)
def api_update_interview(iv_id):
    return update_interview(iv_id, request.get_json() or {})

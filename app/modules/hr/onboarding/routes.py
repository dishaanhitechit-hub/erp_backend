from flask import Blueprint, request
from flask_jwt_extended import jwt_required
from app.middleware.permission_middleware import page_permission
from .service import (
    get_onboarding_list, get_employee_tasks, init_onboarding,
    update_task, add_task, get_onboarding_stats, get_pending_start, delete_task,
    get_ready_to_join, join_candidate,
)

onboarding_bp = Blueprint("onboarding", __name__)


@onboarding_bp.route("", methods=["GET"])
@jwt_required()
@page_permission("onboarding", "VIEW")
def api_onboarding_list():
    data = {"search": request.args.get("search", "")}
    return get_onboarding_list(data)


@onboarding_bp.route("/ready-to-join", methods=["GET"])
@jwt_required()
@page_permission("onboarding", "VIEW", hr=True)
def api_ready_to_join():
    return get_ready_to_join()


@onboarding_bp.route("/join/<int:candidate_id>", methods=["POST"])
@jwt_required()
@page_permission("onboarding", "EDIT", hr=True)
def api_join_candidate(candidate_id):
    return join_candidate(candidate_id, request.get_json(silent=True) or {})


@onboarding_bp.route("/stats", methods=["GET"])
@jwt_required()
@page_permission("onboarding", "VIEW")
def api_onboarding_stats():
    return get_onboarding_stats()


@onboarding_bp.route("/<int:emp_id>", methods=["GET"])
@jwt_required()
@page_permission("onboarding", "VIEW")
def api_employee_tasks(emp_id):
    return get_employee_tasks(emp_id)


@onboarding_bp.route("/<int:emp_id>/init", methods=["POST"])
@jwt_required()
@page_permission("onboarding", "EDIT", hr=True)
def api_init_onboarding(emp_id):
    return init_onboarding(emp_id, request.get_json() or {})


@onboarding_bp.route("/<int:emp_id>/tasks", methods=["POST"])
@jwt_required()
@page_permission("onboarding", "EDIT", hr=True)
def api_add_task(emp_id):
    return add_task(emp_id, request.get_json() or {})


@onboarding_bp.route("/task/<int:task_id>", methods=["PUT"])
@jwt_required()
@page_permission("onboarding", "EDIT")
def api_update_task(task_id):
    return update_task(task_id, request.get_json() or {})


@onboarding_bp.route("/pending-start", methods=["GET"])
@jwt_required()
@page_permission("onboarding", "VIEW", hr=True)
def api_pending_start():
    return get_pending_start()


@onboarding_bp.route("/task/<int:task_id>", methods=["DELETE"])
@jwt_required()
@page_permission("onboarding", "EDIT", hr=True)
def api_delete_task(task_id):
    return delete_task(task_id)

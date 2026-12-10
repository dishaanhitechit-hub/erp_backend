from flask import Blueprint, request
from flask_jwt_extended import jwt_required

from app.middleware.permission_middleware import page_permission
from .service import (
    list_exits, get_exit, exit_candidates, compute, create_exit, update_exit, submit_exit,
    approve_exit, send_back_exit, mark_paid, cancel_exit, print_exit,
)

exit_bp = Blueprint("hr_exit", __name__)


@exit_bp.route("", methods=["GET"])
@jwt_required()
@page_permission("employee_fnf", "VIEW")
def api_list():
    return list_exits(request.args)


@exit_bp.route("/employees", methods=["GET"])
@jwt_required()
@page_permission("employee_fnf", "VIEW")
def api_candidates():
    return exit_candidates()


@exit_bp.route("/compute", methods=["POST"])
@jwt_required()
@page_permission("employee_fnf", "VIEW")
def api_compute():
    return compute(request.get_json() or {})


@exit_bp.route("/<int:exit_id>", methods=["GET"])
@jwt_required()
@page_permission("employee_fnf", "VIEW")
def api_get(exit_id):
    return get_exit(exit_id)


@exit_bp.route("", methods=["POST"])
@jwt_required()
@page_permission("employee_fnf", "EDIT")
def api_create():
    return create_exit(request.get_json() or {})


@exit_bp.route("/<int:exit_id>", methods=["PUT"])
@jwt_required()
@page_permission("employee_fnf", "EDIT")
def api_update(exit_id):
    return update_exit(exit_id, request.get_json() or {})


@exit_bp.route("/<int:exit_id>/submit", methods=["POST"])
@jwt_required()
@page_permission("employee_fnf", "EDIT")
def api_submit(exit_id):
    return submit_exit(exit_id)


@exit_bp.route("/<int:exit_id>/approve", methods=["POST"])
@jwt_required()
@page_permission("employee_fnf", "VIEW")
def api_approve(exit_id):
    return approve_exit(exit_id)


@exit_bp.route("/<int:exit_id>/send-back", methods=["POST"])
@jwt_required()
@page_permission("employee_fnf", "VIEW")
def api_send_back(exit_id):
    return send_back_exit(exit_id, request.get_json() or {})


@exit_bp.route("/<int:exit_id>/paid", methods=["POST"])
@jwt_required()
@page_permission("employee_fnf", "VIEW")
def api_paid(exit_id):
    return mark_paid(exit_id, request.get_json() or {})


@exit_bp.route("/<int:exit_id>/cancel", methods=["POST"])
@jwt_required()
@page_permission("employee_fnf", "EDIT")
def api_cancel(exit_id):
    return cancel_exit(exit_id, request.get_json() or {})


@exit_bp.route("/print/<string:print_uuid>", methods=["GET"])
def api_print(print_uuid):
    return print_exit(print_uuid)

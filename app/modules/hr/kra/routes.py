from flask import Blueprint, request
from flask_jwt_extended import jwt_required

from . import service

kra_bp = Blueprint("hr_kra", __name__)
# Everyone may call these: the service shows a person their own sheet, a reporting manager
# the sheets of their team, and HR (fy_kra VIEW / EDIT) everybody's.


def _body():
    return request.get_json(silent=True) or {}


@kra_bp.route("/meta", methods=["GET"])
@jwt_required()
def api_meta():
    return service.meta(request.args.get("fy"))


@kra_bp.route("/sheets", methods=["GET"])
@jwt_required()
def api_list():
    return service.list_sheets(request.args.get("fy"), request.args.get("scope") or "mine")


@kra_bp.route("/sheets", methods=["POST"])
@jwt_required()
def api_create():
    return service.create(_body())


@kra_bp.route("/sheets/<int:sheet_id>", methods=["GET"])
@jwt_required()
def api_detail(sheet_id):
    return service.detail(sheet_id)


@kra_bp.route("/sheets/<int:sheet_id>", methods=["PUT"])
@jwt_required()
def api_update(sheet_id):
    return service.update(sheet_id, _body())


@kra_bp.route("/sheets/<int:sheet_id>", methods=["DELETE"])
@jwt_required()
def api_delete(sheet_id):
    return service.delete_draft(sheet_id)


@kra_bp.route("/sheets/<int:sheet_id>/action", methods=["POST"])
@jwt_required()
def api_action(sheet_id):
    return service.act(sheet_id, _body())

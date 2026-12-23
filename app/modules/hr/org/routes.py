from flask import Blueprint, request
from flask_jwt_extended import get_jwt_identity, jwt_required

from . import service as svc

org_bp = Blueprint("hr_org", __name__)


def _body():
    return request.get_json(silent=True) or {}


@org_bp.route("", methods=["GET"])
@jwt_required()
def api_chart():
    return svc.get_chart(get_jwt_identity())


@org_bp.route("/people", methods=["GET"])
@jwt_required()
def api_people():
    return svc.list_people(get_jwt_identity())


@org_bp.route("/assignments", methods=["PUT"])
@jwt_required()
def api_assign():
    return svc.set_assignment(_body(), get_jwt_identity())


# ── the hierarchy itself: Admin 2 login only ──

@org_bp.route("/positions", methods=["POST"])
@jwt_required()
def api_add():
    return svc.add_position(_body(), get_jwt_identity())


@org_bp.route("/positions/<int:position_id>", methods=["PUT", "DELETE"])
@jwt_required()
def api_position(position_id):
    if request.method == "DELETE":
        return svc.delete_position(position_id, get_jwt_identity())
    return svc.update_position(position_id, _body(), get_jwt_identity())


@org_bp.route("/positions/<int:position_id>/place", methods=["PUT"])
@jwt_required()
def api_place(position_id):
    return svc.place_position(position_id, _body(), get_jwt_identity())


@org_bp.route("/old", methods=["GET", "POST"])
@jwt_required()
def api_old():
    if request.method == "POST":
        return svc.move_old(_body(), get_jwt_identity())
    return svc.list_old(get_jwt_identity())

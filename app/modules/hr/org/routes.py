from flask import Blueprint, request
from flask_jwt_extended import get_jwt_identity, jwt_required

from . import service as svc

org_bp = Blueprint("hr_org", __name__)


def _body():
    return request.get_json(silent=True) or {}


@org_bp.route("/projects", methods=["GET"])
@jwt_required()
def api_projects():
    return svc.list_projects(get_jwt_identity())


@org_bp.route("", methods=["GET"])
@jwt_required()
def api_tree():
    return svc.get_tree(request.args.get("projectCode"), get_jwt_identity())


@org_bp.route("/nodes", methods=["POST"])
@jwt_required()
def api_add():
    return svc.add_node(_body(), get_jwt_identity())


@org_bp.route("/nodes/<int:node_id>/move", methods=["PUT"])
@jwt_required()
def api_move(node_id):
    return svc.move_node(node_id, _body(), get_jwt_identity())


@org_bp.route("/nodes/<int:node_id>/place", methods=["PUT"])
@jwt_required()
def api_place(node_id):
    return svc.place_node(node_id, _body(), get_jwt_identity())


@org_bp.route("/nodes/<int:node_id>/look", methods=["PUT"])
@jwt_required()
def api_look(node_id):
    return svc.set_look(node_id, _body(), get_jwt_identity())


@org_bp.route("/colors", methods=["POST"])
@jwt_required()
def api_colors():
    # POST, not PUT: PUT /hr/org-structure/<project_code> belongs to modules/hr/org_structure
    return svc.set_colors(_body(), get_jwt_identity())


@org_bp.route("/draft", methods=["POST"])
@jwt_required()
def api_draft():
    return svc.save_draft(_body(), get_jwt_identity())


@org_bp.route("/arrange", methods=["POST"])
@jwt_required()
def api_arrange():
    return svc.auto_arrange(_body(), get_jwt_identity())


@org_bp.route("/nodes/<int:node_id>", methods=["DELETE"])
@jwt_required()
def api_remove(node_id):
    return svc.remove_node(node_id, get_jwt_identity())


@org_bp.route("/people", methods=["GET"])
@jwt_required()
def api_people():
    return svc.list_people(request.args.get("projectCode"), get_jwt_identity())


@org_bp.route("/designations", methods=["POST", "PUT", "DELETE"])
@jwt_required()
def api_designations():
    change = {"POST": svc.add_designation, "PUT": svc.update_designation, "DELETE": svc.delete_designation}
    return change[request.method](_body(), get_jwt_identity())

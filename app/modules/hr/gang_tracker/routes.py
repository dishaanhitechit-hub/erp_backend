from flask import Blueprint, request
from flask_jwt_extended import jwt_required, get_jwt_identity
from app.middleware.permission_middleware import page_permission
from .service import list_members, get_member, create_member, update_member, delete_member, add_followup, list_skills

gang_tracker_bp = Blueprint("gang_tracker", __name__)


@gang_tracker_bp.route("", methods=["GET"])
@jwt_required()
@page_permission("recruitment", "VIEW")
def api_list():
    return list_members(request.args.to_dict())


@gang_tracker_bp.route("/skills", methods=["GET"])
@jwt_required()
@page_permission("recruitment", "VIEW")
def api_skills():
    return list_skills()


@gang_tracker_bp.route("/<int:member_id>", methods=["GET"])
@jwt_required()
@page_permission("recruitment", "VIEW")
def api_get(member_id):
    return get_member(member_id)


@gang_tracker_bp.route("", methods=["POST"])
@jwt_required()
@page_permission("recruitment", "EDIT")
def api_create():
    user_id = get_jwt_identity()
    return create_member(request.get_json() or {}, user_id=user_id)


@gang_tracker_bp.route("/<int:member_id>", methods=["PUT"])
@jwt_required()
@page_permission("recruitment", "EDIT")
def api_update(member_id):
    return update_member(member_id, request.get_json() or {}, user_id=int(get_jwt_identity()))


@gang_tracker_bp.route("/<int:member_id>", methods=["DELETE"])
@jwt_required()
@page_permission("recruitment", "EDIT")
def api_delete(member_id):
    return delete_member(member_id)


@gang_tracker_bp.route("/<int:member_id>/followup", methods=["POST"])
@jwt_required()
@page_permission("recruitment", "EDIT")
def api_followup(member_id):
    return add_followup(member_id, request.get_json() or {})


# ── conversations (topic → people → follow-ups) ──────────────────────────────
from . import thread_service as ts  # noqa: E402


@gang_tracker_bp.route("/people", methods=["GET"])
@jwt_required()
@page_permission("recruitment", "VIEW")
def api_people():
    return ts.list_people(request.args.to_dict())


@gang_tracker_bp.route("/threads", methods=["GET"])
@jwt_required()
@page_permission("recruitment", "VIEW")
def api_threads():
    return ts.list_threads(request.args.to_dict())


@gang_tracker_bp.route("/threads/projects", methods=["GET"])
@jwt_required()
@page_permission("recruitment", "VIEW")
def api_thread_projects():
    return ts.list_thread_projects()


@gang_tracker_bp.route("/threads/<int:thread_id>", methods=["GET"])
@jwt_required()
@page_permission("recruitment", "VIEW")
def api_thread_get(thread_id):
    return ts.get_thread(thread_id)


@gang_tracker_bp.route("/threads", methods=["POST"])
@jwt_required()
@page_permission("recruitment", "EDIT")
def api_thread_create():
    return ts.create_thread(request.get_json() or {}, user_id=int(get_jwt_identity()))


@gang_tracker_bp.route("/threads/<int:thread_id>/entries", methods=["POST"])
@jwt_required()
@page_permission("recruitment", "EDIT")
def api_thread_entry(thread_id):
    return ts.add_entry(thread_id, request.get_json() or {}, user_id=int(get_jwt_identity()))


@gang_tracker_bp.route("/threads/<int:thread_id>", methods=["PUT"])
@jwt_required()
@page_permission("recruitment", "EDIT")
def api_thread_update(thread_id):
    return ts.update_thread(thread_id, request.get_json() or {})


@gang_tracker_bp.route("/threads/<int:thread_id>", methods=["DELETE"])
@jwt_required()
@page_permission("recruitment", "EDIT")
def api_thread_delete(thread_id):
    return ts.delete_thread(thread_id)


# ── mobilization (planned vs deployed manpower per gang / site) ──────────────
from . import mobilization_service as ms  # noqa: E402


@gang_tracker_bp.route("/mobilization", methods=["GET"])
@jwt_required()
@page_permission("recruitment", "VIEW")
def api_mob_list():
    return ms.list_mobilizations(request.args.to_dict())


@gang_tracker_bp.route("/mobilization/options", methods=["GET"])
@jwt_required()
@page_permission("recruitment", "VIEW")
def api_mob_options():
    return ms.mobilization_options()


@gang_tracker_bp.route("/mobilization/<int:mid>", methods=["GET"])
@jwt_required()
@page_permission("recruitment", "VIEW")
def api_mob_get(mid):
    return ms.get_mobilization(mid)


@gang_tracker_bp.route("/mobilization", methods=["POST"])
@jwt_required()
@page_permission("recruitment", "EDIT")
def api_mob_create():
    return ms.create_mobilization(request.get_json() or {}, user_id=get_jwt_identity())


@gang_tracker_bp.route("/mobilization/<int:mid>", methods=["PUT"])
@jwt_required()
@page_permission("recruitment", "EDIT")
def api_mob_update(mid):
    return ms.update_mobilization(mid, request.get_json() or {}, user_id=get_jwt_identity())


@gang_tracker_bp.route("/mobilization/<int:mid>", methods=["DELETE"])
@jwt_required()
@page_permission("recruitment", "EDIT")
def api_mob_delete(mid):
    return ms.delete_mobilization(mid)


# ── gang master (Gang List) ──────────────────────────────────────────────────
from . import gang_service as gs  # noqa: E402


@gang_tracker_bp.route("/gangs", methods=["GET"])
@jwt_required()
@page_permission("recruitment", "VIEW")
def api_gang_list():
    return gs.list_gangs(request.args.to_dict())


@gang_tracker_bp.route("/gangs/<int:gid>", methods=["GET"])
@jwt_required()
@page_permission("recruitment", "VIEW")
def api_gang_get(gid):
    return gs.get_gang(gid)


@gang_tracker_bp.route("/gangs", methods=["POST"])
@jwt_required()
@page_permission("recruitment", "EDIT")
def api_gang_create():
    return gs.create_gang(request.get_json() or {}, user_id=get_jwt_identity())


@gang_tracker_bp.route("/gangs/<int:gid>", methods=["PUT"])
@jwt_required()
@page_permission("recruitment", "EDIT")
def api_gang_update(gid):
    return gs.update_gang(gid, request.get_json() or {}, user_id=get_jwt_identity())


@gang_tracker_bp.route("/gangs/<int:gid>", methods=["DELETE"])
@jwt_required()
@page_permission("recruitment", "EDIT")
def api_gang_delete(gid):
    return gs.delete_gang(gid)


# ── requirements (site · skill · manpower · by when) ─────────────────────────
from . import requirement_service as rs  # noqa: E402


@gang_tracker_bp.route("/mobilization/requirements", methods=["GET"])
@jwt_required()
@page_permission("recruitment", "VIEW")
def api_req_list():
    return rs.list_requirements(request.args.to_dict())


@gang_tracker_bp.route("/mobilization/requirements/<int:rid>", methods=["GET"])
@jwt_required()
@page_permission("recruitment", "VIEW")
def api_req_get(rid):
    return rs.get_requirement(rid)


@gang_tracker_bp.route("/mobilization/requirements", methods=["POST"])
@jwt_required()
@page_permission("recruitment", "EDIT")
def api_req_create():
    return rs.create_requirements(request.get_json() or {}, user_id=get_jwt_identity())


@gang_tracker_bp.route("/mobilization/requirements/<int:rid>", methods=["PUT"])
@jwt_required()
@page_permission("recruitment", "EDIT")
def api_req_update(rid):
    return rs.update_requirement(rid, request.get_json() or {}, user_id=get_jwt_identity())


@gang_tracker_bp.route("/mobilization/requirements/<int:rid>", methods=["DELETE"])
@jwt_required()
@page_permission("recruitment", "EDIT")
def api_req_delete(rid):
    return rs.delete_requirement(rid)


# ── gang list bulk upload ────────────────────────────────────────────────────
@gang_tracker_bp.route("/bulk", methods=["POST"])
@jwt_required()
@page_permission("recruitment", "EDIT")
def api_member_bulk():
    from . import service as svc
    return svc.bulk_members(request.get_json() or {}, user_id=get_jwt_identity())

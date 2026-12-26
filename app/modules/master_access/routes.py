"""Master ID — see every user, enter their account, come back.

GET  /master-access/users                 all users except master IDs
POST /master-access/enter {userId}        token to work as that user
POST /master-access/leave                 end the visit
GET  /master-access/visits                who entered whom, when, from where, when they left
GET  /master-access/visits/<id>/actions   changes made (or refused) during one visit
"""
from functools import wraps

from flask import Blueprint, request
from flask_jwt_extended import get_jwt_identity

from app.middleware.auth_middleware import login_required
from app.middleware.role_middleware import role_of
from app.models.masterAccess import MASTER_ROLE
from app.modules.master_access import service, session
from app.response import res

master_access_bp = Blueprint("master_access", __name__)


def master_only(fn):
    @wraps(fn)
    @login_required
    def wrapper(*args, **kwargs):
        # the role is read from the database, not only from the token
        c = session.claims()
        if c.get("msid") or not c.get("sid") or role_of(get_jwt_identity()) != MASTER_ROLE:
            return res("Access denied", code=403)
        return fn(*args, **kwargs)
    return wrapper


@master_access_bp.route("/users", methods=["GET"])
@master_only
def users_route():
    return service.list_users()


@master_access_bp.route("/enter", methods=["POST"])
@master_only
def enter_route():
    data = request.get_json(silent=True)
    return service.enter_user(data.get("userId") if isinstance(data, dict) else None)


@master_access_bp.route("/leave", methods=["POST"])
@login_required
def leave_route():
    return service.leave()


@master_access_bp.route("/visits", methods=["GET"])
@master_only
def visits_route():
    return service.list_visits()


@master_access_bp.route("/visits/<int:visit_id>/actions", methods=["GET"])
@master_only
def actions_route(visit_id):
    return service.list_actions(visit_id)

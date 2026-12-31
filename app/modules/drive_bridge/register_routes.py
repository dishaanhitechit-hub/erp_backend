"""/document-register — Edox Drive's Document Register inside the ERP.

The pages, documents, public links and access lists live in Edox Drive. The ERP passes the
signed-in user's request on, saying who they are and whether they are a super admin; Drive
decides what they may do (so an ERP user needs no Drive account).

    GET  /status            show the menu item? (super admin, or someone given access to a page)
    GET  /people?q=         ERP users to give access to (only for people who manage a page)
    POST /<page>/members    give an ERP user access { userId, role }
    everything else         passed on, if it is in _ALLOWED

Previews, downloads and ZIPs do not pass through the ERP: Drive gives a 10-minute address
for them (POST /<page>/tickets) and the browser gets the file from Drive directly.
"""

import re

from flask import Blueprint, g, request
from sqlalchemy import or_

from app.middleware.auth_middleware import login_required
from app.models.user import User
from app.modules.drive_bridge import drive_client as drive
from app.response import res
from app.utils.guest_mask import is_guest_request

document_register_bp = Blueprint("document_register", __name__)

MAX_PIECE = 8 * 1024 * 1024
ROLES = ("view", "add", "manage")

_PAGE = r"[0-9a-f-]{36}"
_DOC = r"[\w-]{1,16}"
_ALLOWED = [(methods, re.compile(rx)) for methods, rx in (
    ("GET POST", r""),
    ("GET PATCH DELETE", _PAGE),
    ("GET", rf"{_PAGE}/deleted"),
    ("PATCH DELETE", rf"{_PAGE}/documents/{_DOC}"),
    ("POST", rf"{_PAGE}/documents/{_DOC}/restore"),
    ("POST", rf"{_PAGE}/uploads"),
    ("GET PUT DELETE", rf"{_PAGE}/uploads/{_PAGE}"),
    ("POST", rf"{_PAGE}/uploads/{_PAGE}/complete"),
    ("GET", rf"{_PAGE}/members"),
    ("PATCH DELETE", rf"{_PAGE}/members/{_PAGE}"),
    ("GET POST", rf"{_PAGE}/links"),
    ("PATCH DELETE", rf"{_PAGE}/links/{_PAGE}"),
    ("POST", rf"{_PAGE}/tickets"),
)]


def _user():
    """The signed-in user, read from the database (a role in the token may be old)."""
    user = User.query.get(g.current_user["id"])
    if user is None or user.is_active is False or is_guest_request():
        raise drive.DriveError("You don't have access to this.", 403, "forbidden")
    return user


def _drive(method, path, user, **kw):
    is_super = bool(user.global_role and user.global_role.name == "super_admin")
    return drive.call(method, f"/api/registers{path}", user.id, erp_name=user.username, erp_super=is_super, **kw)


def _answer(fn):
    try:
        return res("", fn())
    except drive.DriveError as e:
        # a 401 is about the ERP's own secret, never about this person's login (the website would sign them out)
        status = e.status if e.status != 401 and 400 <= e.status < 600 else 502
        return res(e.message, {"code": e.code}, status)


@document_register_bp.route("/status", methods=["GET"])
@login_required
def status():
    """Asked by the side menu on every login: never fails, and doesn't wait long for Drive."""
    off = {"showMenu": False, "canCreate": False}
    if not drive.enabled():
        return res("", off)
    try:
        data = _drive("GET", "", _user(), timeout=5)
    except drive.DriveError:
        return res("", off)
    return res("", {"showMenu": data["can_create"] or bool(data["registers"]), "canCreate": data["can_create"]})


@document_register_bp.route("/people", methods=["GET"])
@login_required
def people():
    def find():
        mine = _drive("GET", "", _user())
        if not any(p["can_manage"] for p in mine["registers"]):
            raise drive.DriveError("Only people who manage a page can do this.", 403, "forbidden")
        q = (request.args.get("q") or "").strip()[:100]
        if not q:
            return {"people": []}
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        rows = (User.query.filter(User.is_active.isnot(False),
                                  or_(User.username.ilike(like, escape="\\"), User.email.ilike(like, escape="\\"),
                                      User.emp_code.ilike(like, escape="\\")))
                .order_by(User.username).limit(30).all())
        return {"people": [{"id": u.id, "name": u.username, "email": u.email, "empCode": u.emp_code} for u in rows
                           if not (u.global_role and u.global_role.name in ("guest", "master"))]}
    return _answer(find)


@document_register_bp.route("/<page_id>/members", methods=["POST"])
@login_required
def add_member(page_id):
    def add():
        body = request.get_json(silent=True) or {}
        user_id, role = body.get("userId"), body.get("role")
        person = User.query.get(user_id) if isinstance(user_id, int) else None
        if person is None or person.is_active is False or role not in ROLES or not re.fullmatch(_PAGE, page_id):
            raise drive.DriveError("Choose an active ERP user and view, add or manage.", 400, "invalid")
        # name and mail come from our own database, never from the browser
        return _drive("POST", f"/{page_id}/members", _user(), json={
            "type": "erp", "id": str(person.id), "role": role, "name": person.username, "email": person.email})
    return _answer(add)


@document_register_bp.route("/", defaults={"path": ""}, methods=["GET", "POST"], strict_slashes=False)
@document_register_bp.route("/<path:path>", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
@login_required
def pass_on(path):
    def go():
        if not any(request.method in methods.split() and rx.fullmatch(path) for methods, rx in _ALLOWED):
            raise drive.DriveError("Not found.", 404, "not_found")
        kw = {}
        if request.method == "PUT":                                  # a piece of an upload
            if (request.content_length or 0) > MAX_PIECE:
                raise drive.DriveError("Piece too large.", 413, "too_large")
            kw = {"data": request.get_data(), "params": {"offset": request.args.get("offset", type=int, default=0)}}
        elif request.method in ("POST", "PATCH"):
            kw = {"json": request.get_json(silent=True) or {}}
        return _drive(request.method, f"/{path}" if path else "", _user(), **kw)
    return _answer(go)

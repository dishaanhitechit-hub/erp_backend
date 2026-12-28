from flask import Blueprint, request
from flask_jwt_extended import jwt_required

from app.middleware.permission_middleware import page_permission
from app.response import res
from . import service

notices_bp = Blueprint("hr_notices", __name__)
PAGES = ("circular", "notice")


def _body():
    return request.get_json(silent=True) or {}


# ── for every logged-in user: their own ──
@notices_bp.route("/mine", methods=["GET"])
@jwt_required()
def api_mine():
    return service.mine(request.args.get("kind"), unread_only=request.args.get("unread") == "1")


@notices_bp.route("/<int:notice_id>/read", methods=["POST"])
@jwt_required()
def api_read(notice_id):
    return service.mark_read(notice_id)


# ── for HR (the right on Circular / Notice is checked per record in the service) ──
@notices_bp.route("", methods=["GET"])
@jwt_required()
@page_permission(PAGES, "VIEW")
def api_list():
    return service.list_notices(request.args.get("kind"))


@notices_bp.route("", methods=["POST"])
@jwt_required()
@page_permission(PAGES, "EDIT")
def api_create():
    return service.create(_body())


@notices_bp.route("/employees", methods=["GET"])
@jwt_required()
@page_permission(PAGES, "EDIT")
def api_employees():
    return service.employees()


@notices_bp.route("/pictures", methods=["POST"])
@jwt_required()
@page_permission(PAGES, "EDIT")
def api_picture():
    if (request.content_length or 0) > 6 * 1024 * 1024:   # before the body is read
        return res("The picture is larger than 5 MB.", {}, 413)
    return service.upload_picture(request.files.get("file"))


@notices_bp.route("/<int:notice_id>", methods=["GET"])
@jwt_required()
@page_permission(PAGES, "VIEW")
def api_detail(notice_id):
    return service.detail(notice_id)


@notices_bp.route("/<int:notice_id>", methods=["PUT"])
@jwt_required()
@page_permission(PAGES, "EDIT")
def api_update(notice_id):
    return service.update(notice_id, _body())


@notices_bp.route("/<int:notice_id>", methods=["DELETE"])
@jwt_required()
@page_permission(PAGES, "EDIT")
def api_delete(notice_id):
    return service.delete_draft(notice_id)


@notices_bp.route("/<int:notice_id>/publish", methods=["POST"])
@jwt_required()
@page_permission(PAGES, "EDIT", hr=True)
def api_publish(notice_id):
    return service.publish(notice_id)


@notices_bp.route("/<int:notice_id>/withdraw", methods=["POST"])
@jwt_required()
@page_permission(PAGES, "EDIT", hr=True)
def api_withdraw(notice_id):
    return service.withdraw(notice_id)


@notices_bp.route("/<int:notice_id>/website", methods=["POST"])
@jwt_required()
@page_permission(PAGES, "EDIT", hr=True)
def api_website(notice_id):
    return service.set_website(notice_id, _body().get("on_website") is True)


@notices_bp.route("/<int:notice_id>/whatsapp", methods=["POST"])
@jwt_required()
@page_permission(PAGES, "EDIT", hr=True)
def api_whatsapp(notice_id):
    return service.send_whatsapp_again(notice_id)

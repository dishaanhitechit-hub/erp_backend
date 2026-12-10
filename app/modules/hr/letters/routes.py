from flask import Blueprint, request
from flask_jwt_extended import jwt_required

from .service import (
    list_letters, get_letter, letter_sources, prefill, create_letter, update_letter,
    issue_letter, respond_letter, cancel_letter, print_letter,
)

# Permission is checked inside the service: the page code depends on the letter type
# (offer_letter / appointment_letter / employee_fnf).
letters_bp = Blueprint("hr_letters", __name__)


@letters_bp.route("", methods=["GET"])
@jwt_required()
def api_list():
    return list_letters(request.args)


@letters_bp.route("/sources", methods=["GET"])
@jwt_required()
def api_sources():
    return letter_sources(request.args)


@letters_bp.route("/prefill", methods=["GET"])
@jwt_required()
def api_prefill():
    return prefill(request.args)


@letters_bp.route("/<int:letter_id>", methods=["GET"])
@jwt_required()
def api_get(letter_id):
    return get_letter(letter_id)


@letters_bp.route("", methods=["POST"])
@jwt_required()
def api_create():
    return create_letter(request.get_json() or {})


@letters_bp.route("/<int:letter_id>", methods=["PUT"])
@jwt_required()
def api_update(letter_id):
    return update_letter(letter_id, request.get_json() or {})


@letters_bp.route("/<int:letter_id>/issue", methods=["POST"])
@jwt_required()
def api_issue(letter_id):
    return issue_letter(letter_id)


@letters_bp.route("/<int:letter_id>/respond", methods=["POST"])
@jwt_required()
def api_respond(letter_id):
    return respond_letter(letter_id, request.get_json() or {})


@letters_bp.route("/<int:letter_id>/cancel", methods=["POST"])
@jwt_required()
def api_cancel(letter_id):
    return cancel_letter(letter_id, request.get_json() or {})


@letters_bp.route("/print/<string:print_uuid>", methods=["GET"])
def api_print(print_uuid):
    # public by uuid, like the other print pages
    return print_letter(print_uuid)

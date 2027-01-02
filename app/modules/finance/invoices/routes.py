"""Look-ups for choosing an invoice (debit note, credit note, journal)."""
from flask import Blueprint, request

from app.middleware.auth_middleware import login_required
from app.response import res
from . import note_numbers, service, track

invoices_bp = Blueprint("finance_invoices", __name__)


@invoices_bp.route("/orders", methods=["GET"])
@login_required
def api_orders():
    return service.order_list(request.args.to_dict())


@invoices_bp.route("/list", methods=["GET"])
@login_required
def api_invoices():
    return service.invoice_list(request.args.to_dict())


@invoices_bp.route("/detail", methods=["GET"])
@login_required
def api_invoice():
    return service.get_invoice_detail(request.args.to_dict())


@invoices_bp.route("/note-number", methods=["GET"])
@login_required
def api_note_number():
    """?type=purchase|sale & projectCode [& number & excludeId] — number of a debit / credit note"""
    a = request.args
    project = (a.get("projectCode") or "").strip()
    try:
        kind = service.kind_of(a.get("type"))
    except ValueError as e:
        return res(str(e), [], 400)
    if not project:
        return res("projectCode required", [], 400)
    return res("Note number", note_numbers.check(kind, project, a.get("number"), a.get("excludeId", type=int)), 200)


@invoices_bp.route("/reasons", methods=["GET"])
@login_required
def api_reasons():
    return service.reason_list(request.args.to_dict())


@invoices_bp.route("/track", methods=["GET"])
@login_required
def api_track():
    return track.track(request.args.to_dict())


@invoices_bp.route("/reconcile", methods=["GET"])
@login_required
def api_reconcile():
    return track.reconcile(request.args.to_dict())

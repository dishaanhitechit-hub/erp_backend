"""Look-ups for choosing an invoice (debit note, credit note, journal)."""
from flask import Blueprint, request

from app.middleware.auth_middleware import login_required
from . import service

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


@invoices_bp.route("/reasons", methods=["GET"])
@login_required
def api_reasons():
    return service.reason_list(request.args.to_dict())

# app/modules/suggestions/routes.py
#
# GET /suggestions/<context>?...
#
# Read-only, context-aware history for the form the user is filling or
# approving. See HISTORICAL_SUGGESTIONS_PLAN.md and suggestions/common.py.

from flask import Blueprint, g, request

from app.middleware.auth_middleware import login_required
from app.response import res
from app.modules.traceability.access import TraceAccess
from app.modules.suggestions import providers
from app.modules.suggestions.common import Params

suggestions_bp = Blueprint("suggestions", __name__)

PROVIDERS = {
    "item_purchase": providers.item_purchase,        # Material PO (create / edit / approve)
    "item_work_order": providers.item_work_order,    # Service / work order
    "item_indent": providers.item_indent,            # Indent
    "item_enquiry": providers.item_enquiry,          # Enquiry
    "po_line_receipts": providers.po_line_receipts,  # GRN
    "pw_line_receipts": providers.pw_line_receipts,  # SRN
    "grn_line_billing": providers.grn_line_billing,  # E-Reconcile bill (BRB / BVS / BSS)
    "item_stock": providers.item_stock,              # GIN, DC, stock
    "vendor_summary": providers.vendor_summary,      # BRR, payment request, purchase bill, payment, PO header
    "item_sale": providers.item_sale,                # Sale order
    "boq_billing": providers.boq_billing,            # Client billing (claim / certified)
    "cc_entries": providers.cc_entries,              # Docket, journal, payment voucher, purchase bill
}


@suggestions_bp.route("/<string:context>", methods=["GET"])
@login_required
def get_suggestions(context):
    fn = PROVIDERS.get(context)
    if not fn:
        return res("Unknown suggestion type", None, 404)
    try:
        data = fn(Params(request.args), TraceAccess(g.current_user["id"]))
    except ValueError as e:
        return res(str(e), None, 400)
    data["context"] = context
    data.setdefault("links", {})
    data.setdefault("filters", [])
    return res("Suggestions fetched", data, 200)

from flask import Blueprint, request, g
from flask_jwt_extended import jwt_required, get_jwt_identity
from app.middleware.auth_middleware import login_required

from app.modules.resources.grn.grn_pdf_rl_service import (
    generate_grn_pdf,
    verify_grn_pdf,
    serve_grn_pdf_file,
)

# MAINTENANCE: tracks which user is in the middle of a write operation
from app.utils.txn_tracker import TransactionTracker

from app.modules.resources.grn.service import (
    get_orders_by_vendor,
    get_order_items_for_grn,
    create_grn,
    get_grn_list,
    get_grn_details,
    submit_grn,
    approve_grn,
    reback_grn,
    reject_grn,
    edit_grn,
    get_grn_history,
    get_grn_by_uuid,
    get_grn_my_approval_status,
)

grn_bp = Blueprint("grn", __name__)


# ==========================================
# GET ORDERS BY VENDOR  (filter panel)
# ==========================================

@grn_bp.route(
    "/vendor-orders",
    methods=["GET"]
)
@jwt_required()
def api_vendor_orders():

    data = {
        "vendorId":         request.args.get("vendorId"),
        "projectCode":      request.args.get("projectCode"),
        "receivedCategory": request.args.get("receivedCategory"),
        "itemCategory":     request.args.get("itemCategory"),
        "costHead":         request.args.get("costHead"),
    }

    return get_orders_by_vendor(data)


# ==========================================
# GET ORDER ITEMS FOR GRN GRID
# ==========================================

@grn_bp.route(
    "/order-items/<int:order_id>",
    methods=["GET"]
)
@jwt_required()
def api_order_items_for_grn(order_id):

    # grn_id = request.args.get("grnId", type=int)

    return get_order_items_for_grn(order_id)   ##, grn_id=grn_id)


# ==========================================
# CREATE GRN
# ==========================================

@grn_bp.route(
    "/create",
    methods=["POST"]
)
@jwt_required()
def api_create_grn():

    user_id = get_jwt_identity()

    # MAINTENANCE: mark open — user has started creating a GRN
    TransactionTracker.mark_open(user_id, "grn_create")

    response = create_grn(
        data=dict(request.form),
        user_id=user_id,
        files=request.files
    )

    # MAINTENANCE: GRN saved — mark closed
    TransactionTracker.mark_closed(user_id)

    return response


# ==========================================
# BULK UPLOAD  (Excel: GRN + Items sheets; backfills Indent + PO)
# ==========================================

def _is_super():
    from flask_jwt_extended import get_jwt
    return get_jwt().get("role") == "super_admin"


@grn_bp.route("/bulk/reference", methods=["GET"])
@jwt_required()
def api_bulk_grn_reference():
    from app.modules.resources.grn.bulk_import import get_bulk_grn_reference
    return get_bulk_grn_reference(request.args.to_dict(), int(get_jwt_identity()), _is_super())


@grn_bp.route("/bulk/validate", methods=["POST"])
@jwt_required()
def api_bulk_grn_validate():
    from app.modules.resources.grn.bulk_import import validate_bulk_grn
    return validate_bulk_grn(request.get_json(silent=True) or {}, int(get_jwt_identity()), _is_super())


@grn_bp.route("/bulk/import", methods=["POST"])
@jwt_required()
def api_bulk_grn_import():
    from app.modules.resources.grn.bulk_import import import_bulk_grn
    user_id = int(get_jwt_identity())
    TransactionTracker.mark_open(user_id, "grn_bulk_import")
    try:
        return import_bulk_grn(request.get_json(silent=True) or {}, user_id, _is_super())
    finally:
        TransactionTracker.mark_closed(user_id)


# ==========================================
# READ A SUPPLIER'S DOCUMENT (AI) — proposes the form's values, saves no GRN
# ==========================================

def _ai(fn, *args):
    """fn(*args) as an answer; a problem for the user comes as AiError."""
    from app.modules.ai.usage import AiError
    from app.response import res
    try:
        return res("ok", fn(*args))
    except AiError as exc:
        return res(str(exc), [], exc.code)


@grn_bp.route("/ai/status", methods=["GET"])
@jwt_required()
def api_grn_ai_status():
    from app.modules.resources.grn import ai_entry
    return _ai(ai_entry.status)


@grn_bp.route("/ai/read", methods=["POST"])
@jwt_required()
def api_grn_ai_read():
    """Form: file, projectCode, careful=1 (read twice, costs more). Answer: {jobId}; ask /ai/read/<jobId> for the result."""
    from app.modules.resources.grn import ai_entry
    return _ai(lambda: {"jobId": ai_entry.start_read(request.files.get("file"), request.form.get("projectCode"), int(get_jwt_identity()),
                                                     request.form.get("careful") == "1")})


@grn_bp.route("/ai/read/<string:job_id>", methods=["GET"])
@jwt_required()
def api_grn_ai_result(job_id):
    from app.modules.ai import jobs
    return _ai(jobs.state, job_id, int(get_jwt_identity()))


@grn_bp.route("/ai/match", methods=["POST"])
@jwt_required()
def api_grn_ai_match():
    """{suggestionId, projectCode, vendorId, orderId}: compared again after the user's choice. No AI call."""
    from app.modules.resources.grn import ai_entry
    data = request.get_json(silent=True) or {}
    return _ai(ai_entry.rematch, data.get("suggestionId"), data.get("projectCode"), int(get_jwt_identity()), data.get("vendorId"), data.get("orderId"))


@grn_bp.route("/ai/discard", methods=["POST"])
@jwt_required()
def api_grn_ai_discard():
    from app.modules.resources.grn import ai_entry
    data = request.get_json(silent=True) or {}
    return _ai(ai_entry.discard, data.get("suggestionId"), data.get("projectCode"), int(get_jwt_identity()))


# ==========================================
# LIST
# ==========================================

@grn_bp.route(
    "/list",
    methods=["GET"]
)
@jwt_required()
def api_grn_list():

    data = {
        "projectCode":    request.args.get("projectCode"),
        "vendorId":       request.args.get("vendorId"),
        "orderId":        request.args.get("orderId"),
        "workflowStatus": request.args.get("workflowStatus"),
        "search":         request.args.get("search"),
    }

    return get_grn_list(data)


# ==========================================
# DETAILS
# ==========================================

@grn_bp.route(
    "/details/<int:grn_id>",
    methods=["GET"]
)
@jwt_required()
def api_grn_details(grn_id):

    return get_grn_details(grn_id)


# ==========================================
# SUBMIT
# ==========================================

@grn_bp.route(
    "/submit/<int:grn_id>",
    methods=["POST"]
)
@jwt_required()
def api_submit_grn(grn_id):

    user_id = get_jwt_identity()

    return submit_grn(
        grn_id=grn_id,
        submitted_by=user_id
    )


# ==========================================
# APPROVE
# ==========================================

@grn_bp.route(
    "/approve/<int:grn_id>",
    methods=["POST"]
)
@jwt_required()
def api_approve_grn(grn_id):

    user_id = get_jwt_identity()

    data = request.json or {}

    return approve_grn(
        grn_id=grn_id,
        approved_by=user_id,
        comments=data.get("comments")
    )


# ==========================================
# REBACK
# ==========================================

@grn_bp.route(
    "/reback/<int:grn_id>",
    methods=["POST"]
)
@jwt_required()
def api_reback_grn(grn_id):

    user_id = get_jwt_identity()

    data = request.json or {}

    return reback_grn(
        grn_id=grn_id,
        reback_by=user_id,
        comments=data.get("comments")
    )


# ==========================================
# REJECT
# ==========================================

@grn_bp.route(
    "/reject/<int:grn_id>",
    methods=["POST"]
)
@jwt_required()
def api_reject_grn(grn_id):

    user_id = get_jwt_identity()

    data = request.json or {}

    return reject_grn(
        grn_id=grn_id,
        rejected_by=user_id,
        comments=data.get("comments")
    )


# ==========================================
# EDIT GRN
# ==========================================

@grn_bp.route(
    "/edit/<int:grn_id>",
    methods=["PUT"]
)
@jwt_required()
def api_edit_grn(grn_id):

    user_id = get_jwt_identity()

    # MAINTENANCE: mark open — user is editing an existing GRN
    TransactionTracker.mark_open(user_id, "grn_edit")

    response = edit_grn(
        grn_id=grn_id,
        data=dict(request.form),
        user_id=user_id,
        files=request.files
    )

    # MAINTENANCE: edit complete — mark closed
    TransactionTracker.mark_closed(user_id)

    return response


# ==========================================
# HISTORY
# ==========================================

@grn_bp.route(
    "/history/<int:grn_id>",
    methods=["GET"]
)
@jwt_required()
def api_grn_history(grn_id):

    return get_grn_history(grn_id)


@grn_bp.route("/generate-pdf/<int:grn_id>", methods=["GET"])
@jwt_required()
def api_generate_grn_pdf(grn_id):
    base_url = request.host_url
    force    = request.args.get("force", "0") == "1"
    return generate_grn_pdf(grn_id, base_url, force=force)


@grn_bp.route("/verify/<string:token>", methods=["GET"])
def api_verify_grn_pdf(token):
    return verify_grn_pdf(token)


@grn_bp.route("/pdf-file/<path:relative_path>", methods=["GET"])
def api_serve_grn_pdf(relative_path):
    return serve_grn_pdf_file(relative_path)


# ==========================================
# GET FULL GRN DETAILS BY UUID
# GET /api/grn/uuid/<grn_uuid>
# ==========================================

@grn_bp.route("/uuid/<string:grn_uuid>", methods=["GET"])
def api_grn_by_uuid(grn_uuid):
    return get_grn_by_uuid(grn_uuid)


@grn_bp.route("/<int:grn_id>", methods=["DELETE"])
@login_required
def api_delete_grn(grn_id):
    from .service import delete_grn
    return delete_grn(grn_id)


@grn_bp.route("/my-approval-status/<int:grn_id>", methods=["GET"])
@login_required
def api_grn_my_approval_status(grn_id):
    user = g.current_user
    return get_grn_my_approval_status(grn_id, user["id"])

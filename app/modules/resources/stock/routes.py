from flask import Blueprint, request
from flask_jwt_extended import jwt_required, get_jwt_identity
from datetime import datetime

from app.utils.pagination import MAX_LIMIT, get_page_params
from app.response import res
from app.utils.date_utils import parse_date
from app.modules.resources.stock.service import (
    get_stock_list,
    get_stock_item_movements,
    get_stock_item_detail,
    get_stock_ledger_summary,
    get_stock_batches,
    get_stock_ledger_movements,
    get_closing_stock_list,
    get_closing_stock_detail,
    create_closing_stock,
    finalize_closing_stock,
    delete_closing_stock,
)

stock_bp = Blueprint("stock", __name__)


# ══════════════════════════════════════════════════════════════════
# GET /resource/stock/list
# Query params:
#   project_code  (required)
#   item_category (optional)
#   cc_code       (optional)
#   as_of_date    (optional) stock as at this date, default all
# ══════════════════════════════════════════════════════════════════

@stock_bp.route("/list", methods=["GET"])
@jwt_required()
def stock_list():
    project_code  = request.args.get("project_code", "").strip()
    item_category = request.args.get("item_category", "").strip() or None
    cc_codes      = [c.strip() for c in request.args.get("cc_code", "").split(",") if c.strip()] or None
    page          = int(request.args.get("page", 1))
    limit         = int(request.args.get("limit", 10))

    if not project_code:
        return res("project_code is required", [], 400)

    try:
        as_of = parse_date(request.args.get("as_of_date", "").strip() or None, "as_of_date")
    except ValueError as e:
        return res(str(e), [], 400)

    return get_stock_list(project_code, item_category, page, limit, cc_codes=cc_codes, as_of_date=as_of)


# ══════════════════════════════════════════════════════════════════
# GET /resource/stock/item-detail
# Query params:
#   project_code (required)
#   item_code    (required)
# ══════════════════════════════════════════════════════════════════

@stock_bp.route("/item-detail", methods=["GET"])
@jwt_required()
def stock_item_detail():
    project_code  = request.args.get("project_code", "").strip()
    item_code     = request.args.get("item_code", "").strip() or None
    is_asset      = request.args.get("is_asset", "false").strip().lower() == "true"
    search        = request.args.get("search", "").strip() or None
    from_date     = request.args.get("from_date", "").strip() or None
    to_date       = request.args.get("to_date", "").strip() or None
    grn_page      = int(request.args.get("grn_page", 1))
    gin_page      = int(request.args.get("gin_page", 1))
    entries_limit = int(request.args.get("entries_limit", 10))

    if not project_code:
        return res("project_code is required", [], 400)

    if not item_code and not search:
        return res("item_code or search is required", [], 400)

    try:
        from_date = parse_date(from_date, "from_date")
        to_date = parse_date(to_date, "to_date")
    except ValueError as e:
        return res(str(e), [], 400)

    return get_stock_item_detail(
        project_code,
        item_code=item_code,
        is_asset=is_asset,
        search=search,
        from_date=from_date,
        to_date=to_date,
        grn_page=grn_page,
        gin_page=gin_page,
        entries_limit=entries_limit,
    )


# ══════════════════════════════════════════════════════════════════
# GET /resource/stock/item-movements
# ?project_code & item_code [& is_asset & from_date & to_date & page & limit]
# Receipts and issues of one item in one list, newest first, page by page
# ══════════════════════════════════════════════════════════════════

@stock_bp.route("/item-movements", methods=["GET"])
@jwt_required()
def stock_item_movements():
    project_code = request.args.get("project_code", "").strip()
    item_code = request.args.get("item_code", "").strip()
    if not project_code or not item_code:
        return res("project_code and item_code are required", [], 400)
    try:
        from_date = parse_date(request.args.get("from_date", "").strip() or None, "from_date")
        to_date = parse_date(request.args.get("to_date", "").strip() or None, "to_date")
    except ValueError as e:
        return res(str(e), [], 400)
    page, limit = get_page_params(default_limit=50) or (1, 50)
    return get_stock_item_movements(
        project_code, item_code, request.args.get("is_asset", "false").strip().lower() == "true",
        from_date, to_date, page, limit or MAX_LIMIT)


# ══════════════════════════════════════════════════════════════════
# GET /resource/stock/ledger-summary
# Stock positions from stock_ledger (WAC-based), grouped by CC
# ══════════════════════════════════════════════════════════════════

@stock_bp.route("/ledger-summary", methods=["GET"])
@jwt_required()
def stock_ledger_summary():
    project_code = request.args.get("project_code", "").strip()
    as_of_date = request.args.get("as_of_date", "").strip() or None
    if not project_code:
        return res("project_code is required", [], 400)
    return get_stock_ledger_summary(project_code, as_of_date)


# ══════════════════════════════════════════════════════════════════
# GET /resource/stock/batches
# ?project_code & (item_code | item_id | order_item_id) & location_id
# Stock left batch by batch, in the order it would be issued
# ══════════════════════════════════════════════════════════════════

@stock_bp.route("/batches", methods=["GET"])
@jwt_required()
def stock_batches():
    project_code = request.args.get("project_code", "").strip()
    item_code = request.args.get("item_code", "").strip() or None
    item_id = request.args.get("item_id", type=int)
    order_item_id = request.args.get("order_item_id", type=int)
    if not project_code:
        return res("project_code is required", [], 400)
    if not (item_code or item_id or order_item_id):
        return res("item_code, item_id or order_item_id is required", [], 400)
    return get_stock_batches(project_code, item_code, item_id,
                             request.args.get("location_id", "").strip() or None, order_item_id)


# ══════════════════════════════════════════════════════════════════
# GET /resource/stock/ledger-movements
# Chronological stock_ledger entries for one item
# ══════════════════════════════════════════════════════════════════

@stock_bp.route("/ledger-movements", methods=["GET"])
@jwt_required()
def stock_ledger_movements():
    project_code = request.args.get("project_code", "").strip()
    item_code = request.args.get("item_code", "").strip()
    location_id = request.args.get("location_id", "").strip() or None
    from_date = request.args.get("from_date", "").strip() or None
    to_date = request.args.get("to_date", "").strip() or None
    page = int(request.args.get("page", 1))
    limit = int(request.args.get("limit", 50))

    if not project_code:
        return res("project_code is required", [], 400)
    if not item_code:
        return res("item_code is required", [], 400)

    return get_stock_ledger_movements(
        project_code, item_code, location_id, from_date, to_date, page, limit
    )


# ══════════════════════════════════════════════════════════════════
# CLOSING STOCK ROUTES
# ══════════════════════════════════════════════════════════════════

@stock_bp.route("/closing-stock/list", methods=["GET"])
@jwt_required()
def closing_stock_list():
    project_code = request.args.get("project_code", "").strip()
    if not project_code:
        return res("project_code is required", [], 400)
    return get_closing_stock_list(project_code)


@stock_bp.route("/closing-stock/<int:closing_stock_id>", methods=["GET"])
@jwt_required()
def closing_stock_detail(closing_stock_id):
    return get_closing_stock_detail(closing_stock_id)


@stock_bp.route("/closing-stock/create", methods=["POST"])
@jwt_required()
def closing_stock_create():
    user_id = get_jwt_identity()
    data = request.get_json() or {}
    project_code = data.get("project_code", "").strip()
    financial_year_id = data.get("financial_year_id")
    closing_date = data.get("closing_date", "").strip()
    description = data.get("description", "").strip()

    if not project_code or not financial_year_id or not closing_date:
        return res("project_code, financial_year_id, and closing_date are required", None, 400)

    return create_closing_stock(project_code, financial_year_id, closing_date, description, user_id)


@stock_bp.route("/closing-stock/<int:closing_stock_id>/finalize", methods=["POST"])
@jwt_required()
def closing_stock_finalize(closing_stock_id):
    user_id = get_jwt_identity()
    return finalize_closing_stock(closing_stock_id, user_id)


@stock_bp.route("/closing-stock/<int:closing_stock_id>", methods=["DELETE"])
@jwt_required()
def closing_stock_delete(closing_stock_id):
    return delete_closing_stock(closing_stock_id)

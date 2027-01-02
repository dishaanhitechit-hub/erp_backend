from app.utils.date_utils import created_ts
from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from app.extensions import db
from app.utils.pagination import paginate_query
from sqlalchemy.orm import joinedload
from datetime import datetime
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP
import uuid as _uuid
import logging

from app.models.orderMaster import OrderMaster, OrderItem
from app.models.grnMaster import GrnMaster, GrnItem
from app.models.ginMaster import GinMaster, GinItem
from app.models.item import Item
from app.models.stockLedger import StockLedger
from app.models.companies import Company
from app.response import res
from app.cloudinary_uploader import upload_file_to_bunny, delete_file_from_storage
from app.modules.work_flow import (
    is_creator,
    is_current_approver,
    get_first_approver,
    get_next_approver,
    get_gap_level,
    create_history,
    get_history,
    get_approval_steps,
    get_my_approval_status,
)
import json
from app.models.user import User
from app.modules.asset_management.common import AssetError
from app.modules.finance.accounting.stock_ledger_service import StockLedgerError
from app.modules.communication import whatsapp_events as wa
from app.utils.date_utils import parse_entry_date, today_ist
from app.utils.row_lock import locked

logger = logging.getLogger(__name__)

# Issue categories that need a PO reference
PO_REQUIRED_CATEGORIES = {"Return_to_Vendor", "Chargeable_to_Vendor", "Site_Transfer_Order"}
VENDOR_RETURN_CATEGORIES = {"Return_to_Vendor", "Chargeable_to_Vendor"}

# Mapping: GIN issueCategory → which PO category_code values to show
ISSUE_TO_PO_CATEGORY = {
    "Return_to_Vendor":      ["Purchases_Order"],
    "Chargeable_to_Vendor":  ["Purchases_Order"],
    "Site_Transfer_Order":   ["Site_Transfer_Order"],
}


# ══════════════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════════════

def _fmt_date(d):
    if d is None:
        return None
    if isinstance(d, datetime):
        return d.strftime("%Y-%m-%d %H:%M")
    return d.strftime("%Y-%m-%d")


def _total_received_qty(order_item_id):
    """Total approved GRN received qty for an order item."""
    result = (
        db.session.query(
            func.coalesce(func.sum(GrnItem.current_received_qty), 0)
        )
        .join(GrnMaster, GrnMaster.id == GrnItem.grn_id)
        .filter(
            GrnItem.order_item_id == order_item_id,
            GrnMaster.workflow_status == "Approved"
        )
        .scalar()
    )
    return Decimal(str(result or 0))


def _pre_issued_qty(order_item_id):
    """Sum of issue_qty already posted in non-rejected GINs for this order item."""
    result = (
        db.session.query(
            func.coalesce(func.sum(GinItem.issue_qty), 0)
        )
        .join(GinMaster, GinMaster.id == GinItem.gin_id)
        .filter(
            GinItem.order_item_id == order_item_id,
            GinMaster.workflow_status.notin_(("Rejected", "Cancelled"))
        )
        .scalar()
    )
    return Decimal(str(result or 0))


def _stock_qty(order_item_id):
    """Current stock = total received from GRN - total issued in GIN."""
    return _total_received_qty(order_item_id) - _pre_issued_qty(order_item_id)


def _line_stock_qty(gin, gi):
    """Stock a saved GIN line can draw on, for the edit / view screen:
    PO lines  — GRN received − issued on live GINs, this line's own qty added back;
    stock lines — balance at the line's store location, plus whatever this line has
    already taken out of the stock ledger (so an approved GIN still reads right)."""
    if gi.is_asset and not gi.order_item_id:
        return None
    own = Decimal(str(gi.issue_qty or 0))
    if gi.order_item_id:
        live = gin.workflow_status not in ("Rejected", "Cancelled")
        return _stock_qty(gi.order_item_id) + (own if live else Decimal("0"))
    if not gi.item_id:
        return None
    from app.modules.finance.accounting.stock_ledger_service import get_stock_balance
    bal = get_stock_balance(gi.item_id, gin.project_code, gi.stock_location or None)[0]
    taken = (db.session.query(func.coalesce(func.sum(StockLedger.quantity), 0))
             .filter(StockLedger.source_type == "gin", StockLedger.source_id == gin.id,
                     StockLedger.source_line_id == gi.id).scalar())
    return Decimal(str(bal or 0)) - Decimal(str(taken or 0))


def _gin_asset_header(gin):
    from app.modules.asset_management.gin_assets import gin_extras
    return gin_extras(gin)


def generate_ginl_no(line_no):
    return f"GINL{line_no:03d}"


def generate_gin_no():
    last = (
        db.session.query(GinMaster.gin_no)
        .order_by(GinMaster.id.desc())
        .first()
    )
    if last:
        try:
            last_serial = int(last[0])
        except Exception:
            last_serial = 810000
    else:
        last_serial = 810000
    return str(last_serial + 1)


# ══════════════════════════════════════════════════════════════════
# 1. GET ORDERS BY VENDOR  (filter panel)
# ══════════════════════════════════════════════════════════════════

def get_orders_by_vendor(data):
    try:

        vendor_id = data.get("vendorId")
        project_code = data.get("projectCode")

        if not vendor_id:
            return res("vendorId required", [], 400)

        if not project_code:
            return res("projectCode required", [], 400)

        query = OrderMaster.query.filter(
            OrderMaster.vendor_id == vendor_id,
            OrderMaster.project_code == project_code,
            OrderMaster.workflow_status == "Approved"
        )

        issue_category = data.get("issueCategory")
        cost_head = data.get("costHead")

        # Map GIN issue category to PO category_code values
        po_categories = ISSUE_TO_PO_CATEGORY.get(issue_category)
        if po_categories:
            query = query.filter(OrderMaster.category_code.in_(po_categories))

        if cost_head:
            query = query.filter(OrderMaster.cost_head == cost_head)

        rows = query.order_by(OrderMaster.id.desc()).all()

        result = []
        for row in rows:
            result.append({
                "id": row.id,
                "orderNo": row.order_no,
                "orderDate": _fmt_date(row.order_date),
                "categoryCode": row.category_code,
                "subCode": row.sub_code,
                "costHead": row.cost_head,
                "basicAmount": float(row.basic_amount or 0),
                "totalAmount": float(row.total_amount or 0),
                "workflowStatus": row.workflow_status,
            })

        return res("Orders fetched", result, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 2. GET ORDER ITEMS FOR GIN  (populate GIN item grid)
# ══════════════════════════════════════════════════════════════════

def _stock_line(gin, row, order_item_id, item_id, location, qty):
    """
    rate / amount / stock_batch_id of a stock item line: the chosen batch
    (checked), else what oldest-first would take now. Fixed again on approval.
    """
    from app.models.stockLedger import StockBatch
    from app.modules.finance.accounting import stock_ledger_service as sls
    key = sls.stock_ledger_key(order_item_id, item_id)
    if not key:                                 # an Asset Code line: priced by the asset register
        return {"rate": Decimal("0"), "amount": Decimal("0")}
    returned = order_item_id if gin.issue_category in VENDOR_RETURN_CATEGORIES else None
    batch_id = int(row["stockBatchId"]) if row.get("stockBatchId") else None
    if batch_id:
        b = StockBatch.query.get(batch_id)
        if (not b or b.is_reversed or b.item_id != key or b.project_code != gin.project_code
                or (b.location_id or None) != location):
            raise AssetError("The chosen batch is not stock of this item at this store — pick it again")
        if str(b.receipt_date) > str(gin.gin_date)[:10]:
            raise AssetError(f"Batch {b.batch_no} was received on {b.receipt_date:%d-%m-%Y}, after the GIN date")
        if returned and b.order_item_id != int(returned):
            raise AssetError(f"Batch {b.batch_no} did not come on this order, so it cannot be returned against it")
    try:
        taken = sls.plan_issue(key, gin.project_code, location, qty, batch_id=batch_id, order_item_id=returned)
    except sls.StockLedgerError as e:
        raise AssetError(str(e), 409)
    amount = sum((v for _, _, v in taken), Decimal("0"))
    return {"rate": (amount / qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "amount": amount,
            "stock_batch_id": batch_id}


def _stock_line_batches(gin, gi, taken):
    """Batches of a stock item line for screen and print: taken, or planned before approval."""
    from app.modules.finance.accounting import stock_ledger_service as sls
    from app.models.stockLedger import StockBatch
    batch = StockBatch.query.get(gi.stock_batch_id) if gi.stock_batch_id else None
    out = {"stockBatchId": gi.stock_batch_id, "stockBatchNo": batch.batch_no if batch else None,
           "batches": taken.get(gi.id, []), "batchesPlanned": False}
    if gi.id in taken or gin.workflow_status in ("Approved", "Rejected", "Cancelled"):
        return out
    key = sls.stock_ledger_key(gi.order_item_id, gi.item_id)
    out["batchesPlanned"] = True
    if key:
        returned = gi.order_item_id if gin.issue_category in VENDOR_RETURN_CATEGORIES else None
        try:
            rows = sls.plan_issue(key, gin.project_code, gi.stock_location, gi.issue_qty,
                                  batch_id=gi.stock_batch_id, order_item_id=returned)
        except sls.StockLedgerError:
            rows = []                           # stock moved on since the draft; approval says so
        if any(b for b, _, _ in rows):
            out["batches"] = [sls.batch_out(*r) for r in rows]
    return out


def _order_line_names(oi):
    """Code / name / unit of a PO line — an Asset Code line has no item master."""
    if oi.is_asset and oi.asset_code:
        from app.modules.asset_management.registration import asset_tracking
        a = oi.asset
        return {"isAsset": True, "assetCode": oi.asset_code, "itemCode": oi.asset_code,
                "itemName": a.asset_name if a else None,
                "itemUnit": a.unit.unit_name if a and a.unit else None, **asset_tracking(a)}
    return {"isAsset": False, "itemCode": oi.item_code,
            "itemName": oi.item.item_name if oi.item else None,
            "itemUnit": oi.item.unit.unit_name if oi.item and oi.item.unit else None}


def get_order_items_for_gin(order_id):
    """
    Fetches order items for a given order_id.
    Computes stockQty using batched queries (no N+1).
    """
    try:

        order = OrderMaster.query.get(order_id)

        if not order:
            return res("Order not found", [], 404)

        if order.workflow_status != "Approved":
            return res("Order is not approved", [], 400)

        oi_list = order.items
        oi_ids = [oi.id for oi in oi_list]

        # Batch: total received per order_item_id
        received_map = {}
        if oi_ids:
            received_rows = (
                db.session.query(
                    GrnItem.order_item_id,
                    func.coalesce(func.sum(GrnItem.current_received_qty), 0)
                )
                .join(GrnMaster, GrnMaster.id == GrnItem.grn_id)
                .filter(
                    GrnItem.order_item_id.in_(oi_ids),
                    GrnMaster.workflow_status == "Approved"
                )
                .group_by(GrnItem.order_item_id)
                .all()
            )
            received_map = {r[0]: Decimal(str(r[1])) for r in received_rows}

        # Batch: total issued per order_item_id
        issued_map = {}
        if oi_ids:
            issued_rows = (
                db.session.query(
                    GinItem.order_item_id,
                    func.coalesce(func.sum(GinItem.issue_qty), 0)
                )
                .join(GinMaster, GinMaster.id == GinItem.gin_id)
                .filter(
                    GinItem.order_item_id.in_(oi_ids),
                    GinMaster.workflow_status.notin_(("Rejected", "Cancelled"))
                )
                .group_by(GinItem.order_item_id)
                .all()
            )
            issued_map = {r[0]: Decimal(str(r[1])) for r in issued_rows}

        # Batch: WAC per item master in this project (stock is kept per item,
        # whichever PO it came from) = Σ value ÷ Σ qty over its stock positions
        wac_map = {}
        master_ids = {oi.item.id for oi in oi_list if oi.item}
        if master_ids:
            for item_id, q, v in (db.session.query(StockLedger.item_id, func.sum(StockLedger.quantity),
                                                   func.sum(StockLedger.amount))
                                  .filter(StockLedger.item_id.in_(list(master_ids)),
                                          StockLedger.project_code == order.project_code)
                                  .group_by(StockLedger.item_id).all()):
                q, v = Decimal(str(q or 0)), Decimal(str(v or 0))
                if q > 0:
                    wac_map[item_id] = float((v / q).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

        items = []
        for oi in oi_list:
            received = received_map.get(oi.id, Decimal("0"))
            issued = issued_map.get(oi.id, Decimal("0"))
            stock = received - issued

            items.append({
                "orderItemId": oi.id,
                "itemId": oi.item.id if oi.item else None,
                **_order_line_names(oi),
                "note": oi.custom_note,
                "stockQty": float(stock),
                "preIssuedQty": float(issued),
                "wacRate": wac_map.get(oi.item.id, 0) if oi.item else 0,
                "issueQty": 0,
                "stockLocation": None,
                "itemUsedLocation": None,
            })

        data = {
            "orderId": order.id,
            "orderNo": order.order_no,
            "orderDate": _fmt_date(order.order_date),
            "vendorId": order.vendor_id,
            "partyName": order.vendor.ledger_name if order.vendor else None,
            "partyAddress": order.vendor.registered_address if order.vendor else None,
            "partyGstn": order.vendor.gstin if order.vendor else None,
            "projectCode": order.project_code,
            "site": order.project_code,
            "categoryCode": order.category_code,
            "subCode": order.sub_code,
            "costHead": order.cost_head,
            "items": items,
        }

        return res("Order items fetched", data, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 2b. GET STOCK ITEMS FOR GIN  (stock-ledger-based, no PO required)
# ══════════════════════════════════════════════════════════════════

def get_stock_items_for_gin(data):
    """
    Returns items with stock > 0 from stock_ledger for a project + optional location.
    Used for Project_Consumption and other non-PO issue categories.
    Filters by costHead: Fixed_Asset shows only fixed-asset CC items,
    Project_Work excludes them.
    """
    try:
        project_code = data.get("projectCode")
        location_id = data.get("locationId")
        cost_head = data.get("costHead")
        search = data.get("search", "").strip()

        if not project_code:
            return res("projectCode required", [], 400)

        # Stock per (item master, location) = Σ movements (never a stale
        # stored running balance)
        query = (
            db.session.query(
                StockLedger.item_id,
                func.max(StockLedger.item_code).label("item_code"),
                StockLedger.location_id,
                func.sum(StockLedger.quantity).label("running_qty"),
                func.sum(StockLedger.amount).label("running_value"),
            )
            .filter(StockLedger.project_code == project_code)
        )
        if location_id:
            query = query.filter(StockLedger.location_id == location_id)

        # Filter by cost head — same pattern as indent service
        if cost_head:
            from app.models.cc_code import CCCode
            from app.modules.master.asset_cc import fixed_asset_cc_condition
            query = query.join(Item, Item.id == StockLedger.item_id)
            query = query.outerjoin(CCCode, CCCode.id == Item.cc_code_id)
            if cost_head == "Fixed_Asset":
                query = query.filter(CCCode.id.isnot(None), fixed_asset_cc_condition())
            else:
                query = query.filter(
                    (CCCode.id == None) | ~fixed_asset_cc_condition()
                )

        rows = (query.group_by(StockLedger.item_id, StockLedger.location_id)
                .having(func.sum(StockLedger.quantity) > 0).all())

        # Batch-load item master for names and units
        item_ids = list({r.item_id for r in rows})
        item_map = {}
        if item_ids:
            for it in Item.query.options(joinedload(Item.unit)).filter(Item.id.in_(item_ids)).all():
                item_map[it.id] = it

        items = []
        for r in rows:
            master = item_map.get(r.item_id)
            rq = Decimal(str(r.running_qty or 0))
            rv = Decimal(str(r.running_value or 0))
            wac = (rv / rq).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if rq > 0 else Decimal("0")

            item_name = master.item_name if master else None
            item_code = r.item_code or (master.item_code if master else None)
            unit_name = master.unit.unit_name if master and master.unit else None

            # Apply search filter
            if search:
                lower = search.lower()
                if not (
                    (item_name and lower in item_name.lower()) or
                    (item_code and lower in item_code.lower())
                ):
                    continue

            items.append({
                "itemId": r.item_id,
                "itemCode": item_code,
                "itemName": item_name,
                "itemUnit": unit_name,
                "hsnSac": master.hsn_sac if master else None,
                "stockQty": float(rq),
                "stockValue": float(rv),
                "wacRate": float(wac),
                "locationId": r.location_id,
                "issueQty": 0,
                "itemUsedLocation": None,
            })

        items.sort(key=lambda x: (x["itemCode"] or ""))

        return res("Stock items fetched", items, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 3. CREATE GIN
# ══════════════════════════════════════════════════════════════════

def _gin_stock_problem(gin):
    from app.modules.finance.accounting.stock_posting_rules import gin_stock_problem
    db.session.expire(gin, ["items"])
    return gin_stock_problem(gin)


def create_gin(data, user_id, files=None):
    try:
        project_code = data.get("projectCode")

        allowed = is_creator(project_code, "goods_issue_note", user_id)
        if not allowed:
            return res("You are not GIN creator", [], 403)

        items = data.get("items", [])
        if isinstance(items, str):
            items = json.loads(items)

        if not items:
            return res("No items provided", [], 400)

        issue_category = data.get("issueCategory")
        is_po_based = issue_category in PO_REQUIRED_CATEGORIES

        gin_no   = generate_gin_no()
        new_uuid = str(_uuid.uuid4())

        attached_doc = None
        if files:
            doc_file = files.get("attachedDoc")
            if doc_file:
                attached_doc = upload_file_to_bunny(
                    file=doc_file,
                    mainFolder="gin",
                    subFolder=gin_no,
                    fileName="attached_doc"
                )

        order_id_val = data.get("orderId") or None
        vendor_id_val = data.get("vendorId") or None

        VENDOR_REQUIRED_CATEGORIES = {"Return_to_Vendor", "Chargeable_to_Vendor"}
        if issue_category in VENDOR_REQUIRED_CATEGORIES and not vendor_id_val:
            return res(f"Vendor is required for {issue_category} GIN", [], 400)

        gin = GinMaster(
            gin_no=gin_no,
            gin_uuid=new_uuid,
            gin_date=parse_entry_date(data.get("ginDate"), "GIN date") or today_ist(),
            project_code=project_code,
            issue_category=issue_category,
            item_category=data.get("itemCategory"),
            cost_head=data.get("costHead"),
            cost_factor=data.get("costFactor"),
            order_id=int(order_id_val) if order_id_val else None,
            vendor_id=int(vendor_id_val) if vendor_id_val else None,
            site=data.get("site"),
            despatch_from=data.get("despatchFrom"),
            shipping_to=data.get("shippingTo"),
            recommendation_by=data.get("recommendationBy"),
            issue_slip_no=data.get("issueSlipNo"),
            handed_over_to=data.get("handedOverTo"),
            attached_doc=attached_doc,
            workflow_status="Draft",
            current_level=0,
            locked=False,
            created_by=user_id,
        )

        db.session.add(gin)
        db.session.flush()

        from app.modules.finance.accounting.stock_ledger_service import get_stock_balance
        from app.modules.asset_management import gin_assets

        gin_assets.apply_header(gin, data)

        for line_no, row in enumerate(items, start=1):
            issue_qty = Decimal(str(row.get("issueQty") or 0))
            if issue_qty <= 0:
                db.session.rollback()
                return res(f"Invalid issueQty on line {line_no}", [], 400)

            # Asset Code line (inter-project loan): asset register, not stock ledger
            if gin_assets.is_asset_row(row):
                gin_assets.add_asset_line(gin, row, line_no, generate_ginl_no(line_no))
                continue
            gin_assets.check_item_row(gin)

            order_item_id = row.get("orderItemId") or None
            item_id = row.get("itemId") or None
            stock_location = row.get("stockLocation") or None
            item_code = None
            order_item = None

            if is_po_based and order_item_id:
                order_item = OrderItem.query.get(order_item_id)
                if not order_item:
                    db.session.rollback()
                    return res(f"Order item {order_item_id} not found", [], 404)
                item_id = order_item.item.id if order_item.item else None
                item_code = order_item.item_code
                # an Asset Code the register holds: checked there (mark_po_line)
                stock = (issue_qty if gin_assets.register_covers(gin, order_item)
                         else _stock_qty(order_item_id))
                if issue_qty > stock:
                    db.session.rollback()
                    return res(f"Only {stock} qty in stock for item {item_code}", [], 400)
            elif item_id:
                rq, _, _ = get_stock_balance(item_id, project_code, stock_location)
                if issue_qty > rq:
                    item_obj = Item.query.get(item_id)
                    item_code = item_obj.item_code if item_obj else str(item_id)
                    db.session.rollback()
                    return res(f"Only {rq} qty in stock for item {item_code} at {stock_location or 'all locations'}", [], 400)

            gin_item = GinItem(
                gin_id=gin.id,
                order_item_id=int(order_item_id) if order_item_id else None,
                item_id=int(item_id) if item_id else None,
                ginl=generate_ginl_no(line_no),
                issue_qty=issue_qty,
                **_stock_line(gin, row, order_item_id if is_po_based else None, item_id, stock_location, issue_qty),
                stock_location=stock_location,
                item_used_location=row.get("itemUsedLocation"),
            )
            db.session.add(gin_item)
            if order_item is not None:
                gin_assets.mark_po_line(gin, gin_item, order_item, row)

        gin_assets.check_lines(gin)
        db.session.flush()
        problem = _gin_stock_problem(gin)
        if problem:
            db.session.rollback()
            return res(problem, [], 400)
        db.session.commit()

        return res(
            "GIN created",
            {"ginId": gin.id, "ginNo": gin.gin_no, "uuid": gin.gin_uuid},
            201
        )

    except AssetError as e:
        db.session.rollback()
        return res(e.msg, [], e.code)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 4. GIN LIST
# ══════════════════════════════════════════════════════════════════

def get_gin_list(data):
    try:

        if not data.get("projectCode"):
            return res("projectCode required", [], 400)

        query = GinMaster.query.filter(
            GinMaster.project_code == data.get("projectCode")
        )

        if data.get("vendorId"):
            query = query.filter(GinMaster.vendor_id == data.get("vendorId"))

        if data.get("orderId"):
            query = query.filter(GinMaster.order_id == data.get("orderId"))

        if data.get("workflowStatus"):
            query = query.filter(
                GinMaster.workflow_status == data.get("workflowStatus")
            )

        if data.get("search"):
            query = query.filter(
                GinMaster.gin_no.ilike(f"%{data.get('search')}%")
            )

        rows = paginate_query(query.order_by(GinMaster.id.desc()))[0]

        result = []
        for row in rows:
            result.append({
                "id": row.id,
                "createdTs": created_ts(getattr(row, "created_at", None)),
                "ginNo": row.gin_no,
                "ginDate": _fmt_date(row.gin_date),
                "projectCode": row.project_code,
                "orderNo": row.order.order_no if row.order else None,
                "partyName": row.vendor.ledger_name if row.vendor else None,
                "issueCategory": row.issue_category,
                "itemCategory": row.item_category,
                "costHead": row.cost_head,
                "workflowStatus": row.workflow_status,
            })

        return res("GIN list fetched", result, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 5. GIN DETAILS
# ══════════════════════════════════════════════════════════════════

def get_gin_details(gin_id):
    try:

        gin = GinMaster.query.get(gin_id)

        if not gin:
            return res("GIN not found", [], 404)

        is_po_based = gin.issue_category in PO_REQUIRED_CATEGORIES

        # Batch-load order items and item master to avoid N+1
        oi_ids = [gi.order_item_id for gi in gin.items if gi.order_item_id]
        oi_map = {}
        if oi_ids:
            for oi in OrderItem.query.filter(OrderItem.id.in_(oi_ids)).all():
                oi_map[oi.id] = oi

        item_ids = [gi.item_id for gi in gin.items if gi.item_id]
        item_map = {}
        if item_ids:
            for it in Item.query.filter(Item.id.in_(item_ids)).all():
                item_map[it.id] = it

        from app.modules.finance.accounting.stock_ledger_service import taken_by
        taken = taken_by("gin", gin.id)
        items = []
        total_amount = Decimal("0")
        for gi in gin.items:
            oi = oi_map.get(gi.order_item_id)
            master = item_map.get(gi.item_id)

            item_code = None
            item_name = None
            unit_name = None

            if oi and oi.item:
                item_code = oi.item_code
                item_name = oi.item.item_name
                unit_name = oi.item.unit.unit_name if oi.item.unit else None
            elif master:
                item_code = master.item_code
                item_name = master.item_name
                unit_name = master.unit.unit_name if master.unit else None

            rate = float(gi.rate or 0)
            amount = float(gi.amount or 0)
            total_amount += Decimal(str(gi.amount or 0))

            from app.modules.asset_management.gin_assets import gin_item_extras
            _extra = gin_item_extras(gi, gin)
            if not gi.is_asset:
                _extra.update(_stock_line_batches(gin, gi, taken))
            if gi.is_asset and not item_code:
                item_code, item_name, unit_name = (_extra["assetCode"], _extra["assetName"], _extra["assetUnit"])
            items.append({
                **_extra,
                "id": gi.id,
                "orderItemId": gi.order_item_id,
                "itemId": gi.item_id,
                "ginl": gi.ginl,
                "itemCode": item_code,
                "itemName": item_name,
                "itemUnit": unit_name,
                "note": oi.custom_note if oi else None,
                "issueQty": float(gi.issue_qty or 0),
                "stockQty": (lambda q: float(q) if q is not None else None)(_line_stock_qty(gin, gi)),
                "rate": rate,
                "amount": amount,
                "stockLocation": gi.stock_location,
                "itemUsedLocation": gi.item_used_location,
            })

        data = {
            "id": gin.id,
            "ginNo": gin.gin_no,
            "ginDate": _fmt_date(gin.gin_date),
            "uuid": gin.gin_uuid,
            "projectCode": gin.project_code,
            "issueCategory": gin.issue_category,
            "itemCategory": gin.item_category,
            "costHead": gin.cost_head,
            "costFactor": gin.cost_factor,
            "orderId": gin.order_id,
            "orderNo": gin.order.order_no if gin.order else None,
            "orderDate": _fmt_date(gin.order.order_date) if gin.order else None,
            "vendorId": gin.vendor_id,
            "partyName": gin.vendor.ledger_name if gin.vendor else None,
            "partyAddress": gin.vendor.registered_address if gin.vendor else None,
            "partyGstn": gin.vendor.gstin if gin.vendor else None,
            "site": gin.site,
            "despatchFrom": gin.despatch_from,
            "shippingTo": gin.shipping_to,
            "recommendationBy": gin.recommendation_by,
            "issueSlipNo": gin.issue_slip_no,
            "handedOverTo": gin.handed_over_to,
            "attachedDoc": gin.attached_doc,
            "workflowStatus": gin.workflow_status,
            "currentLevel": gin.current_level,
            "locked": gin.locked,
            "isPoRequired": is_po_based,
            **_gin_asset_header(gin),
            "totalAmount": float(total_amount),
            "items": items,
        }

        return res("GIN details fetched", data, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 6. SUBMIT GIN
# ══════════════════════════════════════════════════════════════════

def submit_gin(gin_id, submitted_by=None):
    try:

        gin = locked(GinMaster, gin_id)

        if not gin:
            return res("GIN not found", [], 404)

        if gin.workflow_status not in ["Draft", "Reback"]:
            return res("GIN already submitted", [], 400)

        if not gin.items:
            return res("GIN has no items", [], 400)

        if gin.workflow_status == "Reback":
            gin.current_level = 0

        first_level = get_first_approver(gin.project_code, "goods_issue_note")

        if not first_level:
            gin.workflow_status = "Approved"
            gin.locked = True
            gin.approved_by = submitted_by
            gin.submitted_at = datetime.utcnow()
            gin.final_approved_at = datetime.utcnow()
        else:
            gin.workflow_status = f"Pending_L{first_level.level_no}"
            gin.current_level = first_level.level_no
            gin.locked = True
            gin.submitted_at = datetime.utcnow()

        create_history(
            project_code=gin.project_code,
            module_code="goods_issue_note",
            record_id=gin.id,
            level_no=gin.current_level,
            action="SUBMIT",
            action_by=submitted_by
        )

        gin.submitted_by = submitted_by
        gin.updated_by = submitted_by
        gin.updated_at = datetime.utcnow()

        if gin.workflow_status == "Approved":
            db.session.flush()
            from app.modules.finance.accounting.stock_posting_rules import post_gin_stock
            from app.modules.finance.accounting.posting_engine import post_or_error
            problem = _gin_stock_problem(gin)      # stock may have gone since it was saved
            if problem:
                db.session.rollback()
                return res(problem, [], 400)
            try:
                post_gin_stock(gin.id, user_id=submitted_by)
            except Exception as e:
                logger.error(f"Stock posting failed for GIN {gin.id}: {e}")
                db.session.rollback()
                if isinstance(e, StockLedgerError):          # e.g. the chosen batch ran out meanwhile
                    return res(f"Not approved. {e}", [], 409)
                return res(f"GIN approved but stock posting failed: {e}", [], 500)
            err = post_or_error("gin", gin.id, submitted_by)
            if err:
                db.session.rollback()
                return res(err, [], 400)
            # asset register (loan / site transfer / vendor return): same transaction
            from app.modules.asset_management.gin_assets import on_gin_approved
            try:
                on_gin_approved(gin, submitted_by)
            except AssetError as e:
                db.session.rollback()
                return res(f"Approval failed — asset register: {e.msg}", [], e.code)

        db.session.commit()

        try:
            submitter = User.query.get(submitted_by)
            submitter_name = submitter.username if submitter else str(submitted_by)
            if first_level:
                wa.on_submit(
                    module_code="gin",
                    doc_no=gin.gin_no,
                    uuid=str(gin.gin_uuid),
                    project_code=gin.project_code,
                    submitter_name=submitter_name,
                    approver_user=first_level.user,
                    current_level=first_level.level_no,
                    record_id=gin.id,
                )
        except Exception:
            pass

        return res(
            "GIN submitted successfully",
            {
                "ginId": gin.id,
                "ginNo": gin.gin_no,
                "workflowStatus": gin.workflow_status
            },
            200
        )

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 7. APPROVE GIN
# ══════════════════════════════════════════════════════════════════

def approve_gin(gin_id, approved_by=None, comments=None):
    try:

        gin = locked(GinMaster, gin_id)

        if not gin:
            return res("GIN not found", [], 404)

        if not gin.workflow_status.startswith("Pending"):
            return res("GIN not pending", [], 400)

        allowed = is_current_approver(
            gin.project_code,
            "goods_issue_note",
            gin.current_level,
            approved_by
        )

        if not allowed:
            return res("You are not current approver", [], 403)

        gap = get_gap_level(gin.project_code, "goods_issue_note", gin.current_level)
        if gap:
            return res(f"L{gap} is not assigned. Please assign it before approving.", [], 400)

        next_level = get_next_approver(
            gin.project_code,
            "goods_issue_note",
            gin.current_level
        )

        if next_level:
            create_history(
                project_code=gin.project_code,
                module_code="goods_issue_note",
                record_id=gin.id,
                level_no=gin.current_level,
                action="APPROVE",
                action_by=approved_by,
                comments=comments
            )
            gin.current_level = next_level.level_no
            gin.workflow_status = f"Pending_L{next_level.level_no}"
        else:
            create_history(
                project_code=gin.project_code,
                module_code="goods_issue_note",
                record_id=gin.id,
                level_no=gin.current_level,
                action="FINAL_APPROVE",
                action_by=approved_by,
                comments=comments
            )
            gin.workflow_status = "Approved"
            gin.locked = True
            gin.approved_by = approved_by
            gin.final_approved_at = datetime.utcnow()

            db.session.flush()

            from app.modules.finance.accounting.stock_posting_rules import post_gin_stock
            from app.modules.finance.accounting.posting_engine import post_or_error
            problem = _gin_stock_problem(gin)      # stock may have gone since it was saved
            if problem:
                db.session.rollback()
                return res(problem, [], 400)
            try:
                post_gin_stock(gin.id, user_id=approved_by)
            except Exception as e:
                logger.error(f"Stock posting failed for GIN {gin.id}: {e}")
                db.session.rollback()
                if isinstance(e, StockLedgerError):          # e.g. the chosen batch ran out meanwhile
                    return res(f"Not approved. {e}", [], 409)
                return res(f"Approval saved but stock posting failed: {e}", [], 500)
            err = post_or_error("gin", gin.id, approved_by)
            if err:
                db.session.rollback()
                return res(err, [], 400)
            from app.modules.asset_management.gin_assets import on_gin_approved
            try:
                on_gin_approved(gin, approved_by)
            except AssetError as e:
                db.session.rollback()
                return res(f"Approval failed — asset register: {e.msg}", [], e.code)

        gin.updated_by = approved_by
        gin.updated_at = datetime.utcnow()

        db.session.commit()

        try:
            approver_user = User.query.get(approved_by)
            approver_name = approver_user.username if approver_user else str(approved_by)
            if next_level:
                wa.on_approve(
                    module_code="gin",
                    doc_no=gin.gin_no,
                    uuid=str(gin.gin_uuid),
                    project_code=gin.project_code,
                    approver_name=approver_name,
                    prev_level=gin.current_level,
                    next_approver_user=next_level.user,
                    next_level=next_level.level_no,
                    record_id=gin.id,
                )
            else:
                creator_user = User.query.get(gin.created_by)
                wa.on_final_approve(
                    module_code="gin",
                    doc_no=gin.gin_no,
                    uuid=str(gin.gin_uuid),
                    project_code=gin.project_code,
                    approver_name=approver_name,
                    creator_user=creator_user,
                    record_id=gin.id,
                )
        except Exception:
            pass

        return res(
            "GIN approved successfully",
            {
                "ginId": gin.id,
                "workflowStatus": gin.workflow_status,
                "currentLevel": gin.current_level
            },
            200
        )

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 8. REBACK GIN
# ══════════════════════════════════════════════════════════════════

def reback_gin(gin_id, reback_by=None, comments=None):
    try:

        gin = locked(GinMaster, gin_id)

        if not gin:
            return res("GIN not found", [], 404)

        if not gin.workflow_status.startswith("Pending"):
            return res("GIN not pending", [], 400)

        if not comments:
            return res("Comments required", [], 400)

        allowed = is_current_approver(
            gin.project_code,
            "goods_issue_note",
            gin.current_level,
            reback_by
        )

        if not allowed:
            return res("You are not current approver", [], 403)

        gin.workflow_status = "Reback"
        gin.locked = False
        gin.correction_sent_at = datetime.utcnow()
        gin.updated_by = reback_by
        gin.updated_at = datetime.utcnow()

        create_history(
            project_code=gin.project_code,
            module_code="goods_issue_note",
            record_id=gin.id,
            level_no=gin.current_level,
            action="REBACK",
            action_by=reback_by,
            comments=comments
        )

        db.session.commit()

        try:
            reback_user = User.query.get(reback_by)
            reback_name = reback_user.username if reback_user else str(reback_by)
            creator_user = User.query.get(gin.created_by)
            wa.on_reback(
                module_code="gin",
                doc_no=gin.gin_no,
                uuid=str(gin.gin_uuid),
                project_code=gin.project_code,
                approver_name=reback_name,
                creator_user=creator_user,
                comments=comments,
                record_id=gin.id,
            )
        except Exception:
            pass

        return res(
            "GIN sent for correction",
            {"ginId": gin.id, "workflowStatus": gin.workflow_status},
            200
        )

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 9. REJECT GIN
# ══════════════════════════════════════════════════════════════════

def reject_gin(gin_id, rejected_by=None, comments=None):
    try:

        gin = locked(GinMaster, gin_id)

        if not gin:
            return res("GIN not found", [], 404)

        if not gin.workflow_status.startswith("Pending"):
            return res("GIN not pending", [], 400)

        if not comments:
            return res("Comments required", [], 400)

        allowed = is_current_approver(
            gin.project_code,
            "goods_issue_note",
            gin.current_level,
            rejected_by
        )

        if not allowed:
            return res("You are not current approver", [], 403)

        gin.workflow_status = "Rejected"
        gin.locked = True
        gin.rejected_at = datetime.utcnow()
        gin.rejected_by = rejected_by
        gin.status = "Inactive"
        gin.updated_by = rejected_by
        gin.updated_at = datetime.utcnow()

        create_history(
            project_code=gin.project_code,
            module_code="goods_issue_note",
            record_id=gin.id,
            level_no=gin.current_level,
            action="REJECT",
            action_by=rejected_by,
            comments=comments
        )

        db.session.commit()

        try:
            rejected_user = User.query.get(rejected_by)
            rejected_name = rejected_user.username if rejected_user else str(rejected_by)
            creator_user = User.query.get(gin.created_by)
            wa.on_reject(
                module_code="gin",
                doc_no=gin.gin_no,
                uuid=str(gin.gin_uuid),
                project_code=gin.project_code,
                approver_name=rejected_name,
                creator_user=creator_user,
                comments=comments,
                record_id=gin.id,
            )
        except Exception:
            pass

        return res(
            "GIN rejected",
            {"ginId": gin.id, "workflowStatus": gin.workflow_status},
            200
        )

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 10. EDIT GIN
# ══════════════════════════════════════════════════════════════════

def edit_gin(gin_id, data, user_id, files=None):
    try:

        gin = locked(GinMaster, gin_id)

        if not gin:
            return res("GIN not found", [], 404)

        if gin.locked:
            return res("GIN cannot be edited", [], 400)

        if gin.workflow_status not in ["Draft", "Reback"]:
            return res("Only Draft or Reback GIN can be edited", [], 400)

        allowed = is_creator(gin.project_code, "goods_issue_note", user_id)
        if not allowed:
            return res("You are not GIN creator", [], 403)

        items = data.get("items", [])
        if isinstance(items, str):
            items = json.loads(items)

        if not items:
            return res("Items required", [], 400)

        # update header
        if data.get("ginDate"):
            gin.gin_date = parse_entry_date(data.get("ginDate"), "GIN date")
        if data.get("issueCategory"):
            gin.issue_category = data.get("issueCategory")
        if data.get("itemCategory"):
            gin.item_category = data.get("itemCategory")
        if data.get("costHead"):
            gin.cost_head = data.get("costHead")
        if data.get("costFactor"):
            gin.cost_factor = data.get("costFactor")
        if data.get("orderId"):
            gin.order_id = data.get("orderId")
        if data.get("vendorId"):
            gin.vendor_id = data.get("vendorId")
        if data.get("site"):
            gin.site = data.get("site")
        if data.get("despatchFrom"):
            gin.despatch_from = data.get("despatchFrom")
        if data.get("shippingTo"):
            gin.shipping_to = data.get("shippingTo")
        if data.get("recommendationBy"):
            gin.recommendation_by = data.get("recommendationBy")
        if data.get("issueSlipNo"):
            gin.issue_slip_no = data.get("issueSlipNo")
        if data.get("handedOverTo"):
            gin.handed_over_to = data.get("handedOverTo")

        doc_file = files.get("attachedDoc") if files else None
        if doc_file:
            if gin.attached_doc:
                delete_file_from_storage(gin.attached_doc)
            import time as _time
            gin.attached_doc = upload_file_to_bunny(
                file=doc_file,
                mainFolder="gin",
                subFolder=gin.gin_no,
                fileName=f"attached_doc_{int(_time.time())}"
            )
        elif data.get("clearAttachedDoc") == "true":
            delete_file_from_storage(gin.attached_doc)
            gin.attached_doc = None

        from app.modules.asset_management import gin_assets
        gin_assets.apply_header(gin, data)

        # wipe old items & rebuild
        gin_assets.clear_units(gin.id)
        GinItem.query.filter_by(gin_id=gin.id).delete()
        db.session.flush()

        is_po_based = gin.issue_category in PO_REQUIRED_CATEGORIES
        from app.modules.finance.accounting.stock_ledger_service import get_stock_balance

        for line_no, row in enumerate(items, start=1):
            issue_qty = Decimal(str(row.get("issueQty") or 0))
            if issue_qty <= 0:
                db.session.rollback()
                return res(f"Invalid issueQty on line {line_no}", [], 400)

            if gin_assets.is_asset_row(row):
                gin_assets.add_asset_line(gin, row, line_no, generate_ginl_no(line_no))
                continue
            gin_assets.check_item_row(gin)

            order_item_id = row.get("orderItemId") or None
            item_id = row.get("itemId") or None
            stock_location = row.get("stockLocation") or None
            order_item = None

            if is_po_based and order_item_id:
                order_item = OrderItem.query.get(order_item_id)
                if not order_item:
                    db.session.rollback()
                    return res(f"Order item {order_item_id} not found", [], 404)
                item_id = order_item.item.id if order_item.item else None
                stock = (issue_qty if gin_assets.register_covers(gin, order_item)
                         else _stock_qty(order_item_id))
                if issue_qty > stock:
                    db.session.rollback()
                    return res(f"Only {stock} qty in stock for item {order_item.item_code}", [], 400)
            elif item_id:
                rq, _, _ = get_stock_balance(item_id, gin.project_code, stock_location)
                if issue_qty > rq:
                    item_obj = Item.query.get(item_id)
                    item_code = item_obj.item_code if item_obj else str(item_id)
                    db.session.rollback()
                    return res(f"Only {rq} qty in stock for item {item_code}", [], 400)

            gin_item = GinItem(
                gin_id=gin.id,
                order_item_id=int(order_item_id) if order_item_id else None,
                item_id=int(item_id) if item_id else None,
                ginl=generate_ginl_no(line_no),
                issue_qty=issue_qty,
                **_stock_line(gin, row, order_item_id if is_po_based else None, item_id, stock_location, issue_qty),
                stock_location=stock_location,
                item_used_location=row.get("itemUsedLocation"),
            )
            db.session.add(gin_item)
            if order_item is not None:
                gin_assets.mark_po_line(gin, gin_item, order_item, row)

        gin_assets.check_lines(gin)
        db.session.flush()
        problem = _gin_stock_problem(gin)
        if problem:
            db.session.rollback()
            return res(problem, [], 400)

        if gin.workflow_status == "Reback":
            gin.correction_sent_at = None

        gin.updated_by = user_id
        gin.updated_at = datetime.utcnow()

        db.session.commit()

        return res(
            "GIN updated successfully",
            {"ginId": gin.id, "ginNo": gin.gin_no, "attachedDoc": gin.attached_doc},
            200
        )

    except AssetError as e:
        db.session.rollback()
        return res(e.msg, [], e.code)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 11. GIN HISTORY
# ══════════════════════════════════════════════════════════════════

def get_gin_history(gin_id):
    try:

        gin = GinMaster.query.get(gin_id)

        if not gin:
            return res("GIN not found", [], 404)

        rows = get_history("goods_issue_note", gin.id)

        data = []
        for row in rows:
            data.append({
                "id": row.id,
                "action": row.action,
                "level": row.level_no,
                "comments": row.comments,
                "actionBy": row.user.username if row.user else None,
                "createdAt": (
                    row.created_at.strftime("%Y-%m-%d %H:%M:%S")
                    if row.created_at else None
                ),
            })

        steps = get_approval_steps(
            gin.project_code,
            "goods_issue_note",
            gin,
            rows
        )

        return res("GIN history fetched", {
            "workflowStatus": gin.workflow_status,
            "currentLevel":   gin.current_level,
            "approvalSteps":  steps,
            "history":        data,
        }, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# GET FULL GIN DETAILS BY UUID
# ══════════════════════════════════════════════════════════════════

def _company_info():
    c = Company.query.first()
    if not c:
        return None
    return {
        "companyName":       c.company_name,
        "registeredAddress": c.registered_address,
        "corporateAddress":  c.corporate_address,
        "pan":               c.pan,
        "gstn":              c.gstn,
        "gstnType":          c.gstn_type,
        "state":             c.state,
        "stateCode":         c.state_code,
        "contactPerson":     c.contact_person,
        "contactNumber":     c.contact_number,
        "email":             c.email,
    }


def get_gin_by_uuid(gin_uuid):
    try:
        gin = GinMaster.query.filter_by(gin_uuid=gin_uuid).first()
        if not gin:
            return res("GIN not found", [], 404)

        # ── project ───────────────────────────────────────────────
        proj = gin.project
        project_info = None
        if proj:
            project_info = {
                "projectCode":   proj.project_code,
                "projectName":   proj.project_name if hasattr(proj, "project_name") else None,
                "clientName":    proj.client_name  if hasattr(proj, "client_name")  else None,
                "projectStatus": proj.status        if hasattr(proj, "status")       else None,
            }

        # ── order ─────────────────────────────────────────────────
        order_info = None
        if gin.order:
            order_info = {
                "orderId":  gin.order.id,
                "orderNo":  gin.order.order_no,
                "orderDate": _fmt_date(gin.order.order_date),
            }

        # ── vendor ────────────────────────────────────────────────
        vendor_info = None
        if gin.vendor:
            v = gin.vendor
            vendor_info = {
                "vendorId":          v.id,
                "ledgerCode":        v.ledger_code            if hasattr(v, "ledger_code")            else None,
                "ledgerName":        v.ledger_name            if hasattr(v, "ledger_name")            else None,
                "gstin":             v.gstin                  if hasattr(v, "gstin")                  else None,
                "pan":               v.pan                    if hasattr(v, "pan")                    else None,
                "stateName":         v.state_name             if hasattr(v, "state_name")             else None,
                "registeredAddress": v.registered_address     if hasattr(v, "registered_address")     else None,
                "primaryContact":    v.primary_contact        if hasattr(v, "primary_contact")        else None,
            }

        # ── users ─────────────────────────────────────────────────
        def _uname(rel): return rel.username if rel else None

        # ── items ─────────────────────────────────────────────────
        # Batch-load order items and item master
        oi_ids = [gi.order_item_id for gi in gin.items if gi.order_item_id]
        oi_map = {}
        if oi_ids:
            for oi in OrderItem.query.filter(OrderItem.id.in_(oi_ids)).all():
                oi_map[oi.id] = oi
        item_ids_set = {gi.item_id for gi in gin.items if gi.item_id}
        item_master_map = {}
        if item_ids_set:
            for it in Item.query.filter(Item.id.in_(list(item_ids_set))).all():
                item_master_map[it.id] = it

        from app.modules.finance.accounting.stock_ledger_service import taken_by
        taken = taken_by("gin", gin.id)
        items = []
        total_issue_qty = Decimal('0')
        total_amount = Decimal('0')
        for gi in gin.items:
            oi = oi_map.get(gi.order_item_id)
            master = item_master_map.get(gi.item_id)

            item_name = hsn_sac = unit = item_code = None
            order_qty = 0.0

            if oi and oi.item:
                item_name = oi.item.item_name
                item_code = oi.item_code
                hsn_sac = oi.item.hsn_sac if hasattr(oi.item, "hsn_sac") else None
                unit = oi.item.unit.unit_name if oi.item.unit else None
                order_qty = Decimal(str(oi.qty or 0))
            elif master:
                item_name = master.item_name
                item_code = master.item_code
                hsn_sac = master.hsn_sac if hasattr(master, "hsn_sac") else None
                unit = master.unit.unit_name if master.unit else None

            issue_qty = Decimal(str(gi.issue_qty or 0))
            rate = Decimal(str(gi.rate or 0))
            amount = Decimal(str(gi.amount or 0))
            total_issue_qty += issue_qty
            total_amount += amount

            from app.modules.asset_management.gin_assets import gin_item_extras
            _extra = gin_item_extras(gi, gin)
            if not gi.is_asset:
                _extra.update(_stock_line_batches(gin, gi, taken))
            if gi.is_asset and not item_code:
                item_code, item_name, unit = (_extra["assetCode"], _extra["assetName"], _extra["assetUnit"])
                order_qty = Decimal(str(oi.qty or 0)) if oi else order_qty

            items.append({
                **_extra,
                "ginItemId":        gi.id,
                "ginl":             gi.ginl,
                "orderItemId":      gi.order_item_id,
                "itemId":           gi.item_id,
                "itemCode":         item_code,
                "itemName":         item_name,
                "hsnSac":           hsn_sac,
                "unit":             unit,
                "orderQty":         float(order_qty),
                "issueQty":         float(issue_qty),
                "rate":             float(rate),
                "amount":           float(amount),
                "stockLocation":    gi.stock_location,
                "itemUsedLocation": gi.item_used_location,
            })

        # ── history ───────────────────────────────────────────────
        history_rows = get_history("goods_issue_note", gin.id)
        history = []
        for row in history_rows:
            history.append({
                "id":        row.id,
                "action":    row.action,
                "level":     row.level_no,
                "comments":  row.comments,
                "actionBy":  row.user.username if row.user else None,
                "createdAt": row.created_at.strftime("%Y-%m-%d %H:%M:%S") if row.created_at else None,
            })

        data = {
            "uuid":              gin.gin_uuid,
            "ginId":             gin.id,
            "ginNo":             gin.gin_no,
            "ginDate":           _fmt_date(gin.gin_date),
            "workflowStatus":    gin.workflow_status,
            "status":            gin.status,
            "currentLevel":      gin.current_level,
            "locked":            gin.locked,

            "issueCategory":     gin.issue_category,
            "itemCategory":      gin.item_category,
            "costHead":          gin.cost_head,
            "costFactor":        gin.cost_factor,
            "site":              gin.site,
            "despatchFrom":      gin.despatch_from,
            "shippingTo":        gin.shipping_to,
            "recommendationBy":  gin.recommendation_by,
            "issueSlipNo":       gin.issue_slip_no,
            "handedOverTo":      gin.handed_over_to,
            "attachedDoc":       gin.attached_doc,

            "company":           _company_info(),
            "project":           project_info,
            "order":             order_info,
            "vendor":            vendor_info,

            "createdBy":         _uname(gin.creator),
            "submittedBy":       _uname(gin.submitter),
            "approvedBy":        _uname(gin.approver),
            "rejectedBy":        _uname(gin.rejector),
            "updatedBy":         _uname(gin.updater),

            "createdAt":         _fmt_date(gin.created_at),
            "updatedAt":         _fmt_date(gin.updated_at),
            "submittedAt":       _fmt_date(gin.submitted_at),
            "finalApprovedAt":   _fmt_date(gin.final_approved_at),
            "rejectedAt":        _fmt_date(gin.rejected_at),
            "correctionSentAt":  _fmt_date(gin.correction_sent_at),

            "items":             items,
            "summary": {
                "totalItems":    len(items),
                "totalIssueQty": float(total_issue_qty),
                "totalAmount":   float(total_amount),
            },
            "history":           history,
        }

        return res("GIN details fetched", data, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


def get_gin_my_approval_status(gin_id, user_id):
    try:
        gin = GinMaster.query.get(gin_id)
        if not gin:
            return res("GIN not found", [], 404)
        data = get_my_approval_status(gin.project_code, "goods_issue_note", gin, user_id)
        return res("Approval status", data, 200)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


def delete_gin(gin_id):
    try:
        gin = locked(GinMaster, gin_id)
        if not gin:
            return res("GIN not found", [], 404)
        if gin.locked:
            return res("Only draft GIN can be deleted", [], 400)
        if gin.workflow_status != "Draft":
            return res("Only draft GIN can be deleted", [], 400)
        from app.modules.finance.accounting.deletion_guard import check_posted_before_delete
        can_delete, msg = check_posted_before_delete("GinMaster", gin_id)
        if not can_delete:
            return res(msg, [], 400)
        GinItem.query.filter_by(gin_id=gin.id).delete()
        db.session.delete(gin)
        db.session.commit()
        from app.modules.delete_manager.service import auto_complete_check
        auto_complete_check("GIN", gin_id)
        return res("GIN deleted successfully", [], 200)
    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)

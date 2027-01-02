from app.utils.date_utils import created_ts
from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import selectinload
from app.extensions import db
from app.utils.pagination import paginate_query
from datetime import datetime
from collections import defaultdict
from decimal import Decimal
import logging
import uuid as _uuid

logger = logging.getLogger(__name__)

from app.models.orderMaster import OrderMaster, OrderItem
from app.models.grnMaster import GrnMaster, GrnItem
from app.models.item import Item
from app.models.asset import Asset
from app.models.unit import Unit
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
from app.modules.asset_management.registration import asset_tracking, grn_line_tracking, grn_tracking_out
from app.modules.communication import whatsapp_events as wa
from app.utils.date_utils import parse_date, parse_datetime as _parse_datetime, parse_entry_date, today_ist
from app.utils.row_lock import locked


# ══════════════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════════════

def _fmt_date(d):
    if d is None:
        return None
    if isinstance(d, datetime):
        return d.strftime("%Y-%m-%d %H:%M")
    return d.strftime("%Y-%m-%d")


def _fmt_date_only(d):
    """Return date-only YYYY-MM-DD regardless of whether d is date or datetime."""
    if d is None:
        return None
    return d.strftime("%Y-%m-%d")


def _pre_received_qty(order_item_id):
    """
    Sum of all current_received_qty already posted in approved/submitted GRNs
    for this order item. Dynamically calculated — never stored.
    """
    result = (
        db.session.query(
            func.coalesce(
                func.sum(GrnItem.current_received_qty),
                0
            )
        )
        .join(
            GrnMaster,
            GrnMaster.id == GrnItem.grn_id
        )
        .filter(
            GrnItem.order_item_id == order_item_id,
            GrnMaster.workflow_status.notin_(("Rejected", "Cancelled"))
        )
        .scalar()
    )
    return Decimal(str(result or 0))


def _pre_received_qty_bulk(order_item_ids):
    """
    Batch version of _pre_received_qty — fetches all order items in ONE query.
    Returns dict {order_item_id: Decimal}.
    """
    if not order_item_ids:
        return {}
    rows = (
        db.session.query(
            GrnItem.order_item_id,
            func.coalesce(func.sum(GrnItem.current_received_qty), 0).label("total"),
        )
        .join(GrnMaster, GrnMaster.id == GrnItem.grn_id)
        .filter(
            GrnItem.order_item_id.in_(order_item_ids),
            GrnMaster.workflow_status.notin_(("Rejected", "Cancelled")),
        )
        .group_by(GrnItem.order_item_id)
        .all()
    )
    result = {oid: Decimal("0") for oid in order_item_ids}
    for row in rows:
        result[row.order_item_id] = Decimal(str(row.total or 0))
    return result


def generate_grnl_no(line_no):
    return f"GRNL{line_no:03d}"


def generate_grn_no():
    last = (
        db.session.query(GrnMaster.grn_no)
        .order_by(GrnMaster.id.desc())
        .first()
    )
    if last:
        try:
            last_serial = int(last[0])
        except Exception:
            last_serial = 720000
    else:
        last_serial = 720000
    return str(last_serial + 1)


# ══════════════════════════════════════════════════════════════════
# 1. GET ORDERS BY VENDOR  (filter panel helper)
# ══════════════════════════════════════════════════════════════════

def get_orders_by_vendor(data):
    """
    Input (all from request.args / request.json):
        vendorId          – required
        projectCode       – required
        receivedCategory  – optional  (maps to OrderMaster.category_code)
        itemCategory      – optional  (maps to OrderMaster.sub_code)
        costHead          – optional  (maps to OrderMaster.cost_head)

    Filter logic:
        if receivedCategory is provided → filter by category_code directly
        else → filter by costHead + itemCategory (sub_code) if provided
    """
    try:

        vendor_id = data.get("vendorId")
        project_code = data.get("projectCode")

        if not vendor_id:
            return res("vendorId required", [], 400)

        if not project_code:
            return res("projectCode required", [], 400)

        # ── base query ─────────────────────────────────────────
        query = OrderMaster.query.filter(
            OrderMaster.vendor_id == vendor_id,
            OrderMaster.project_code == project_code,
            OrderMaster.workflow_status == "Approved"
        )

        received_category = data.get("receivedCategory")
        item_category = data.get("itemCategory")
        cost_head = data.get("costHead")

        filtered_query = query
        if received_category:
            filtered_query = filtered_query.filter(
                OrderMaster.category_code == received_category
            )
        if cost_head:
            filtered_query = filtered_query.filter(
                OrderMaster.cost_head == cost_head
            )
        if item_category:
            filtered_query = filtered_query.filter(
                OrderMaster.sub_code == item_category
            )

        rows = filtered_query.order_by(OrderMaster.id.desc()).all()

        # if receivedCategory was provided but matched nothing, fall back to
        # costHead + itemCategory only
        if not rows and received_category:
            fallback_query = query
            if cost_head:
                fallback_query = fallback_query.filter(
                    OrderMaster.cost_head == cost_head
                )
            if item_category:
                fallback_query = fallback_query.filter(
                    OrderMaster.sub_code == item_category
                )
            rows = fallback_query.order_by(OrderMaster.id.desc()).all()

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
# 2. GET ORDER ITEMS FOR GRN  (populate GRN item grid)
# ══════════════════════════════════════════════════════════════════

def get_order_items_for_grn(order_id):
    """
    Fetches order items for a given order_id.
    Dynamically computes pre_received_qty and balance_qty per item.
    """
    try:

        order = OrderMaster.query.get(order_id)

        if not order:
            return res("Order not found", [], 404)

        if order.workflow_status != "Approved":
            return res("Order is not approved", [], 400)

        # Fetch all pre-received quantities in one query
        pre_qty_map = _pre_received_qty_bulk([oi.id for oi in order.items])

        items = []

        for oi in order.items:

            pre_qty = pre_qty_map.get(oi.id, Decimal("0"))
            order_qty = Decimal(str(oi.qty or 0))
            balance_qty = order_qty - pre_qty

            items.append({

                "orderItemId": oi.id,
                "indentNo": (
                    oi.indent_item.indent.indent_no
                    if oi.indent_item and oi.indent_item.indent else None
                ),

                "itemCode": oi.asset_code if oi.is_asset else oi.item_code,
                "itemName": (
                    oi.asset.asset_name if oi.asset else None
                ) if oi.is_asset else (
                    oi.item.item_name if oi.item else None
                ),
                "itemUnit": (
                    oi.asset.unit.unit_name if oi.asset and oi.asset.unit else None
                ) if oi.is_asset else (
                    oi.item.unit.unit_name if oi.item and oi.item.unit else None
                ),
                "isAsset": oi.is_asset,
                **(asset_tracking(oi.asset) if oi.is_asset else {}),
                "note": oi.custom_note,

                # qty columns
                "orderQty": float(order_qty),
                "preReceivedQty": float(pre_qty),
                "balanceQty": float(balance_qty),

                # user fills these
                "currentReceivedQty": 0,
                "useLocation": oi.location,
                "storeLocation": None,
            })

        data = {
            "orderId": order.id,
            "orderNo": order.order_no,
            "orderDate": _fmt_date(order.order_date),
            "vendorId": order.vendor_id,
            "partyName": (
                order.vendor.ledger_name
                if order.vendor else None
            ),
            "partyAddress": (
                order.vendor.registered_address
                if order.vendor else None
            ),
            "partyGstn": (
                order.vendor.gstin
                if order.vendor else None
            ),
            "projectCode": order.project_code,
            "billingAddress": order.billing_address,
            "shippingAddress": order.shipping_address,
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
# 3. CREATE GRN
# ══════════════════════════════════════════════════════════════════

def create_grn(data, user_id, files=None):
    try:

        allowed = is_creator(
            data.get("projectCode"),
            "goods_received_note",
            user_id
        )

        if not allowed:
            return res("You are not GRN creator", [], 403)

        items = data.get("items", [])
        if isinstance(items, str):
            items = json.loads(items)

        if not items:
            return res("No items provided", [], 400)

        grn_no   = generate_grn_no()
        new_uuid = str(_uuid.uuid4())

        # ── file upload ────────────────────────────────────────
        attached_doc = None
        if files:
            doc_file = files.get("attachedDoc")
            if doc_file:
                attached_doc = upload_file_to_bunny(
                    file=doc_file,
                    mainFolder="grn",
                    subFolder=grn_no,
                    fileName="attached_doc"
                )

        grn = GrnMaster(

            grn_no=grn_no,
            grn_uuid=new_uuid,
            grn_date=parse_entry_date(data.get("grnDate"), "GRN date") or today_ist(),
            project_code=data.get("projectCode"),
            received_category=data.get("receivedCategory"),
            item_category=data.get("itemCategory"),
            cost_head=data.get("costHead"),
            order_id=data.get("orderId"),
            vendor_id=data.get("vendorId"),
            billing_address=data.get("billingAddress"),
            shipping_address=data.get("shippingAddress"),
            challan_no=data.get("challanNo"),
            challan_date=_parse_datetime(data.get("challanDate")),
            party_bill_no=data.get("partyBillNo"),
            party_bill_date=parse_date(data.get("partyBillDate"), "Party bill date"),
            deliver_vehicle_no=data.get("deliverVehicleNo"),
            delivered_concern=data.get("deliveredConcern"),
            unloading_datetime=_parse_datetime(data.get("unloadingDatetime")),
            physically_verified_by=data.get("physicallyVerifiedBy"),
            attached_doc=attached_doc,
            workflow_status="Draft",
            current_level=0,
            locked=False,
            created_by=user_id,

        )

        db.session.add(grn)
        db.session.flush()

        # Bulk-fetch pre-received quantities for all items in one query
        _item_ids = [row.get("orderItemId") for row in items if row.get("orderItemId")]
        pre_qty_map = _pre_received_qty_bulk(_item_ids)

        used_serials = set()          # asset serials of the whole GRN
        for line_no, row in enumerate(items, start=1):

            order_item_id = row.get("orderItemId")
            current_received_qty = Decimal(str(row.get("currentReceivedQty") or 0))

            if current_received_qty <= 0:
                db.session.rollback()
                return res(
                    f"Invalid currentReceivedQty for orderItemId {order_item_id}",
                    [], 400
                )

            # ── validate against remaining balance ─────────────
            order_item = OrderItem.query.get(order_item_id)
            if not order_item:
                db.session.rollback()
                return res(
                    f"Order item {order_item_id} not found",
                    [], 404
                )

            pre_qty = pre_qty_map.get(order_item_id, Decimal("0"))
            balance = Decimal(str(order_item.qty or 0)) - pre_qty

            ref_code = order_item.asset_code if order_item.is_asset else order_item.item_code

            if current_received_qty > balance:
                db.session.rollback()
                return res(
                    f"Only {balance} qty remaining for item {ref_code}",
                    [], 400
                )

            if not row.get("storeLocation"):
                db.session.rollback()
                return res(
                    f"Store Location is required for item {ref_code}",
                    [], 400
                )

            if order_item.is_asset:
                unit_name = (
                    order_item.asset.unit.unit_name
                    if order_item.asset and order_item.asset.unit else None
                )
            else:
                unit_name = (
                    order_item.item.unit.unit_name
                    if order_item.item and order_item.item.unit else None
                )

            grn_item = GrnItem(
                grn_id=grn.id,
                order_item_id=order_item_id,
                is_asset=order_item.is_asset,
                item_code=order_item.item_code,
                asset_code=order_item.asset_code,
                unit=unit_name,
                grnl=generate_grnl_no(line_no),
                current_received_qty=current_received_qty,
                use_location=row.get("useLocation"),
                store_location=row.get("storeLocation"),
                **grn_line_tracking(grn.received_category, order_item, row,
                                    current_received_qty, used_serials),
            )

            db.session.add(grn_item)

        if data.get("aiSuggestionId"):      # filled from a document: keep what was proposed beside what was saved
            from app.modules.resources.grn.ai_entry import decide
            db.session.flush()
            decide(data["aiSuggestionId"], grn, data, items, user_id)

        db.session.commit()

        return res(
            "GRN created",
            {"grnId": grn.id, "grnNo": grn.grn_no, "uuid": grn.grn_uuid},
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
# 4. GRN LIST
# ══════════════════════════════════════════════════════════════════

def get_grn_list(data):
    try:

        if not data.get("projectCode"):
            return res("projectCode required", [], 400)

        query = GrnMaster.query.filter(
            GrnMaster.project_code == data.get("projectCode")
        )

        if data.get("vendorId"):
            query = query.filter(
                GrnMaster.vendor_id == data.get("vendorId")
            )

        if data.get("orderId"):
            query = query.filter(
                GrnMaster.order_id == data.get("orderId")
            )

        if data.get("workflowStatus"):
            query = query.filter(
                GrnMaster.workflow_status == data.get("workflowStatus")
            )

        if data.get("search"):
            query = query.filter(
                GrnMaster.grn_no.ilike(f"%{data.get('search')}%")
            )

        rows = (paginate_query(query.options(selectinload(GrnMaster.order), selectinload(GrnMaster.vendor))
                .order_by(GrnMaster.id.desc()))[0])

        result = []
        for row in rows:
            result.append({
                "id": row.id,
                "createdTs": created_ts(getattr(row, "created_at", None)),
                "grnNo": row.grn_no,
                "grnDate": _fmt_date(row.grn_date),
                "projectCode": row.project_code,
                "orderNo": (
                    row.order.order_no
                    if row.order else None
                ),
                "partyName": (
                    row.vendor.ledger_name
                    if row.vendor else None
                ),
                "receivedCategory": row.received_category,
                "itemCategory": row.item_category,
                "costHead": row.cost_head,
                "workflowStatus": row.workflow_status,
            })

        return res("GRN list fetched", result, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 5. GRN DETAILS
# ══════════════════════════════════════════════════════════════════

def get_grn_details(grn_id):
    try:

        grn = GrnMaster.query.get(grn_id)

        if not grn:
            return res("GRN not found", [], 404)

        # Bulk-fetch pre-received quantities for all GRN items in one query
        pre_qty_map = _pre_received_qty_bulk([gi.order_item_id for gi in grn.items])

        tracking = grn_tracking_out(grn)      # asset lines: batch / serial numbers
        items = []
        for gi in grn.items:

            oi = gi.order_item
            pre_qty = pre_qty_map.get(gi.order_item_id, Decimal("0"))

            items.append({

                "id": gi.id,
                "orderItemId": gi.order_item_id,
                "grnl": gi.grnl,
                "indentNo": (
                    oi.indent_item.indent.indent_no
                    if oi and oi.indent_item and oi.indent_item.indent else None
                ),

                "itemCode": (gi.asset_code if gi.is_asset else gi.item_code),
                "itemName": (
                    (oi.asset.asset_name if oi.asset else None)
                    if oi and oi.is_asset else
                    (oi.item.item_name if oi and oi.item else None)
                ),
                "itemUnit": (
                    (oi.asset.unit.unit_name if oi.asset and oi.asset.unit else None)
                    if oi and oi.is_asset else
                    (oi.item.unit.unit_name if oi and oi.item and oi.item.unit else None)
                ),
                "isAsset": gi.is_asset,
                "note": oi.custom_note if oi else None,

                "orderQty": float(oi.qty or 0) if oi else 0,
                "preReceivedQty": float(pre_qty),
                "balanceQty": float(Decimal(str(oi.qty or 0)) - pre_qty) if oi else 0,
                "currentReceivedQty": float(gi.current_received_qty or 0),

                "useLocation": gi.use_location,
                "storeLocation": gi.store_location,
                **tracking.get(gi.id, {}),
            })

        data = {
            "id": grn.id,
            "grnNo": grn.grn_no,
            "grnDate": _fmt_date(grn.grn_date),
            "uuid": grn.grn_uuid,
            "projectCode": grn.project_code,
            "receivedCategory": grn.received_category,
            "itemCategory": grn.item_category,
            "costHead": grn.cost_head,
            "orderId": grn.order_id,
            "orderNo": grn.order.order_no if grn.order else None,
            "orderDate":_fmt_date(grn.order.order_date),
            "vendorId": grn.vendor_id,
            "partyName": (
                grn.vendor.ledger_name if grn.vendor else None
            ),
            "partyAddress": (
                grn.vendor.registered_address if grn.vendor else None
            ),
            "partyGstn": (
                grn.vendor.gstin if grn.vendor else None
            ),
            "billingAddress": grn.billing_address,
            "shippingAddress": grn.shipping_address,
            "challanNo": grn.challan_no,
            "challanDate": _fmt_date_only(grn.challan_date),
            "partyBillNo": grn.party_bill_no,
            "partyBillDate": _fmt_date(grn.party_bill_date),
            "deliverVehicleNo": grn.deliver_vehicle_no,
            "deliveredConcern": grn.delivered_concern,
            "unloadingDatetime": _fmt_date(grn.unloading_datetime),
            "physicallyVerifiedBy": grn.physically_verified_by,
            "attachedDoc": grn.attached_doc,
            "workflowStatus": grn.workflow_status,
            "currentLevel": grn.current_level,
            "locked": grn.locked,
            "items": items,
        }

        return res("GRN details fetched", data, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 6. SUBMIT GRN
# ══════════════════════════════════════════════════════════════════

def submit_grn(grn_id, submitted_by=None):
    try:

        grn = locked(GrnMaster, grn_id)

        if not grn:
            return res("GRN not found", [], 404)

        if grn.workflow_status not in ["Draft", "Reback"]:
            return res("GRN already submitted", [], 400)

        if not grn.items:
            return res("GRN has no items", [], 400)

        # chain lock: a GRN can only go up once its PO is approved
        # (bulk-uploaded GRNs are created against a Draft backfilled PO)
        if grn.order and grn.order.workflow_status != "Approved":
            return res(
                f"PO {grn.order.order_no} is {grn.order.workflow_status} — "
                f"approve the PO before submitting this GRN",
                [], 400
            )

        if grn.workflow_status == "Reback":
            grn.current_level = 0

        first_level = get_first_approver(
            grn.project_code,
            "goods_received_note"
        )

        if not first_level:

            # ── auto approve ───────────────────────────────────
            grn.workflow_status = "Approved"
            grn.locked = True
            grn.approved_by = submitted_by
            grn.submitted_at = datetime.utcnow()
            grn.final_approved_at = datetime.utcnow()

        else:

            grn.workflow_status = f"Pending_L{first_level.level_no}"
            grn.current_level = first_level.level_no
            grn.locked = True
            grn.submitted_at = datetime.utcnow()

        create_history(
            project_code=grn.project_code,
            module_code="goods_received_note",
            record_id=grn.id,
            level_no=grn.current_level,
            action="SUBMIT",
            action_by=submitted_by
        )

        grn.submitted_by = submitted_by
        grn.updated_by = submitted_by
        grn.updated_at = datetime.utcnow()

        if grn.workflow_status == "Approved":
            db.session.flush()
            from app.modules.finance.accounting.stock_posting_rules import post_grn_stock
            from app.modules.finance.accounting.posting_engine import post_or_error
            try:
                post_grn_stock(grn.id, user_id=submitted_by)
            except Exception as e:
                logger.error(f"Stock posting failed for GRN {grn.id}: {e}")
                db.session.rollback()
                return res(f"Approval failed — stock posting error: {e}", [], 500)
            err = post_or_error("grn", grn.id, submitted_by)
            if err:
                db.session.rollback()
                return res(err, [], 400)

            # Asset Code lines → asset register (failure stops the approval)
            from app.modules.asset_management.registration import on_grn_approved
            from app.modules.asset_management.common import AssetError
            try:
                on_grn_approved(grn, user_id=submitted_by)
            except AssetError as e:
                db.session.rollback()
                return res(f"Approval failed — asset registration: {e.msg}", [], e.code)

        db.session.commit()

        try:
            submitter = User.query.get(submitted_by)
            submitter_name = submitter.username if submitter else str(submitted_by)
            if first_level:
                wa.on_submit(
                    module_code="grn",
                    doc_no=grn.grn_no,
                    uuid=str(grn.grn_uuid),
                    project_code=grn.project_code,
                    submitter_name=submitter_name,
                    approver_user=first_level.user,
                    current_level=first_level.level_no,
                    record_id=grn.id,
                )
        except Exception:
            pass

        return res(
            "GRN submitted successfully",
            {
                "grnId": grn.id,
                "grnNo": grn.grn_no,
                "workflowStatus": grn.workflow_status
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
# 7. APPROVE GRN
# ══════════════════════════════════════════════════════════════════

def approve_grn(grn_id, approved_by=None, comments=None):
    try:

        grn = locked(GrnMaster, grn_id)

        if not grn:
            return res("GRN not found", [], 404)

        if not grn.workflow_status.startswith("Pending"):
            return res("GRN not pending", [], 400)

        allowed = is_current_approver(
            grn.project_code,
            "goods_received_note",
            grn.current_level,
            approved_by
        )

        if not allowed:
            return res("You are not current approver", [], 403)

        gap = get_gap_level(grn.project_code, "goods_received_note", grn.current_level)
        if gap:
            return res(f"L{gap} is not assigned. Please assign it before approving.", [], 400)

        next_level = get_next_approver(
            grn.project_code,
            "goods_received_note",
            grn.current_level
        )

        if next_level:

            create_history(
                project_code=grn.project_code,
                module_code="goods_received_note",
                record_id=grn.id,
                level_no=grn.current_level,
                action="APPROVE",
                action_by=approved_by,
                comments=comments
            )

            grn.current_level = next_level.level_no
            grn.workflow_status = f"Pending_L{next_level.level_no}"

        else:

            create_history(
                project_code=grn.project_code,
                module_code="goods_received_note",
                record_id=grn.id,
                level_no=grn.current_level,
                action="FINAL_APPROVE",
                action_by=approved_by,
                comments=comments
            )

            grn.workflow_status = "Approved"
            grn.locked = True
            grn.approved_by = approved_by
            grn.final_approved_at = datetime.utcnow()

            db.session.flush()

            from app.modules.finance.accounting.stock_posting_rules import post_grn_stock
            from app.modules.finance.accounting.posting_engine import post_or_error
            try:
                post_grn_stock(grn.id, user_id=approved_by)
            except Exception as e:
                logger.error(f"Stock posting failed for GRN {grn.id}: {e}")
                db.session.rollback()
                return res(f"Approval failed — stock posting error: {e}", [], 500)
            err = post_or_error("grn", grn.id, approved_by)
            if err:
                db.session.rollback()
                return res(err, [], 400)

            # Asset Code lines → asset register (failure stops the approval)
            from app.modules.asset_management.registration import on_grn_approved
            from app.modules.asset_management.common import AssetError
            try:
                on_grn_approved(grn, user_id=approved_by)
            except AssetError as e:
                db.session.rollback()
                return res(f"Approval failed — asset registration: {e.msg}", [], e.code)

        grn.updated_by = approved_by
        grn.updated_at = datetime.utcnow()

        db.session.commit()

        try:
            approver_user = User.query.get(approved_by)
            approver_name = approver_user.username if approver_user else str(approved_by)
            if next_level:
                wa.on_approve(
                    module_code="grn",
                    doc_no=grn.grn_no,
                    uuid=str(grn.grn_uuid),
                    project_code=grn.project_code,
                    approver_name=approver_name,
                    prev_level=grn.current_level,
                    next_approver_user=next_level.user,
                    next_level=next_level.level_no,
                    record_id=grn.id,
                )
            else:
                creator_user = User.query.get(grn.created_by)
                wa.on_final_approve(
                    module_code="grn",
                    doc_no=grn.grn_no,
                    uuid=str(grn.grn_uuid),
                    project_code=grn.project_code,
                    approver_name=approver_name,
                    creator_user=creator_user,
                    record_id=grn.id,
                )
        except Exception:
            pass

        return res(
            "GRN approved successfully",
            {
                "grnId": grn.id,
                "workflowStatus": grn.workflow_status,
                "currentLevel": grn.current_level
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
# 8. REBACK GRN
# ══════════════════════════════════════════════════════════════════

def reback_grn(grn_id, reback_by=None, comments=None):
    try:

        grn = locked(GrnMaster, grn_id)

        if not grn:
            return res("GRN not found", [], 404)

        if not grn.workflow_status.startswith("Pending"):
            return res("GRN not pending", [], 400)

        if not comments:
            return res("Comments required", [], 400)

        allowed = is_current_approver(
            grn.project_code,
            "goods_received_note",
            grn.current_level,
            reback_by
        )

        if not allowed:
            return res("You are not current approver", [], 403)

        grn.workflow_status = "Reback"
        grn.locked = False
        grn.correction_sent_at = datetime.utcnow()
        grn.updated_by = reback_by
        grn.updated_at = datetime.utcnow()

        create_history(
            project_code=grn.project_code,
            module_code="goods_received_note",
            record_id=grn.id,
            level_no=grn.current_level,
            action="REBACK",
            action_by=reback_by,
            comments=comments
        )

        db.session.commit()

        try:
            reback_user = User.query.get(reback_by)
            reback_name = reback_user.username if reback_user else str(reback_by)
            creator_user = User.query.get(grn.created_by)
            wa.on_reback(
                module_code="grn",
                doc_no=grn.grn_no,
                uuid=str(grn.grn_uuid),
                project_code=grn.project_code,
                approver_name=reback_name,
                creator_user=creator_user,
                comments=comments,
                record_id=grn.id,
            )
        except Exception:
            pass

        return res(
            "GRN sent for correction",
            {
                "grnId": grn.id,
                "workflowStatus": grn.workflow_status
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
# 9. REJECT GRN
# ══════════════════════════════════════════════════════════════════

def reject_grn(grn_id, rejected_by=None, comments=None):
    try:

        grn = locked(GrnMaster, grn_id)

        if not grn:
            return res("GRN not found", [], 404)

        if not grn.workflow_status.startswith("Pending"):
            return res("GRN not pending", [], 400)

        if not comments:
            return res("Comments required", [], 400)

        allowed = is_current_approver(
            grn.project_code,
            "goods_received_note",
            grn.current_level,
            rejected_by
        )

        if not allowed:
            return res("You are not current approver", [], 403)

        grn.workflow_status = "Rejected"
        grn.locked = True
        grn.rejected_at = datetime.utcnow()
        grn.rejected_by = rejected_by
        grn.status = "Inactive"
        grn.updated_by = rejected_by
        grn.updated_at = datetime.utcnow()

        create_history(
            project_code=grn.project_code,
            module_code="goods_received_note",
            record_id=grn.id,
            level_no=grn.current_level,
            action="REJECT",
            action_by=rejected_by,
            comments=comments
        )

        db.session.commit()

        try:
            rejected_user = User.query.get(rejected_by)
            rejected_name = rejected_user.username if rejected_user else str(rejected_by)
            creator_user = User.query.get(grn.created_by)
            wa.on_reject(
                module_code="grn",
                doc_no=grn.grn_no,
                uuid=str(grn.grn_uuid),
                project_code=grn.project_code,
                approver_name=rejected_name,
                creator_user=creator_user,
                comments=comments,
                record_id=grn.id,
            )
        except Exception:
            pass

        return res(
            "GRN rejected",
            {
                "grnId": grn.id,
                "workflowStatus": grn.workflow_status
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
# 10. EDIT GRN
# ══════════════════════════════════════════════════════════════════

def edit_grn(grn_id, data, user_id, files=None):
    try:

        grn = locked(GrnMaster, grn_id)

        if not grn:
            return res("GRN not found", [], 404)

        # ── lock check ─────────────────────────────────────────
        if grn.locked:
            return res("GRN cannot be edited", [], 400)

        # ── only Draft / Reback can edit ───────────────────────
        if grn.workflow_status not in ["Draft", "Reback"]:
            return res("Only Draft or Reback GRN can be edited", [], 400)

        # ── creator check ──────────────────────────────────────
        allowed = is_creator(grn.project_code, "goods_received_note", user_id)
        if not allowed:
            return res("You are not GRN creator", [], 403)

        # ── items required ─────────────────────────────────────
        items = data.get("items", [])
        if isinstance(items, str):
            items = json.loads(items)

        if not items:
            return res("Items required", [], 400)

        # ── update header fields ───────────────────────────────
        if data.get("grnDate"):
            grn.grn_date = parse_entry_date(data.get("grnDate"), "GRN date")
        if data.get("receivedCategory"):
            grn.received_category = data.get("receivedCategory")
        if data.get("itemCategory"):
            grn.item_category = data.get("itemCategory")
        if data.get("costHead"):
            grn.cost_head = data.get("costHead")
        if data.get("orderId"):
            grn.order_id = data.get("orderId")
        if data.get("vendorId"):
            grn.vendor_id = data.get("vendorId")
        if data.get("billingAddress"):
            grn.billing_address = data.get("billingAddress")
        if data.get("shippingAddress"):
            grn.shipping_address = data.get("shippingAddress")
        if data.get("challanNo"):
            grn.challan_no = data.get("challanNo")
        if data.get("partyBillNo"):
            grn.party_bill_no = data.get("partyBillNo")
        if data.get("partyBillDate"):
            grn.party_bill_date = parse_date(data.get("partyBillDate"), "partyBillDate")
        if data.get("deliverVehicleNo"):
            grn.deliver_vehicle_no = data.get("deliverVehicleNo")
        if data.get("deliveredConcern"):
            grn.delivered_concern = data.get("deliveredConcern")
        if data.get("unloadingDatetime"):
            grn.unloading_datetime = _parse_datetime(data.get("unloadingDatetime"))
        if data.get("physicallyVerifiedBy"):
            grn.physically_verified_by = data.get("physicallyVerifiedBy")
        if data.get("challanDate"):
            grn.challan_date = _parse_datetime(data.get("challanDate"))

        # ── file update ────────────────────────────────────────
        if data.get("clearAttachedDoc") == "true":
            delete_file_from_storage(grn.attached_doc)
            grn.attached_doc = None
        elif files:
            doc_file = files.get("attachedDoc")
            if doc_file:
                if grn.attached_doc:
                    delete_file_from_storage(grn.attached_doc)
                import time as _time
                grn.attached_doc = upload_file_to_bunny(
                    file=doc_file,
                    mainFolder="grn",
                    subFolder=grn.grn_no,
                    fileName=f"attached_doc_{int(_time.time())}"
                )

        # ── wipe old items & rebuild ───────────────────────────
        GrnItem.query.filter_by(grn_id=grn.id).delete()
        db.session.flush()

        # Bulk-fetch pre-received quantities after the wipe so current GRN is excluded
        _item_ids = [row.get("orderItemId") for row in items if row.get("orderItemId")]
        pre_qty_map = _pre_received_qty_bulk(_item_ids)

        used_serials = set()          # asset serials of the whole GRN
        for line_no, row in enumerate(items, start=1):

            order_item_id = row.get("orderItemId")
            current_received_qty = Decimal(str(row.get("currentReceivedQty") or 0))

            if current_received_qty <= 0:
                db.session.rollback()
                return res(
                    f"Invalid currentReceivedQty for orderItemId {order_item_id}",
                    [], 400
                )

            order_item = OrderItem.query.get(order_item_id)
            if not order_item:
                db.session.rollback()
                return res(
                    f"Order item {order_item_id} not found",
                    [], 404
                )

            # pre_received excludes current GRN (already wiped above)
            pre_qty = pre_qty_map.get(order_item_id, Decimal("0"))
            balance = Decimal(str(order_item.qty or 0)) - pre_qty

            ref_code = order_item.asset_code if order_item.is_asset else order_item.item_code

            if current_received_qty > balance:
                db.session.rollback()
                return res(
                    f"Only {balance} qty remaining for item {ref_code}",
                    [], 400
                )

            if not row.get("storeLocation"):
                db.session.rollback()
                return res(
                    f"Store Location is required for item {ref_code}",
                    [], 400
                )

            if order_item.is_asset:
                unit_name = (
                    order_item.asset.unit.unit_name
                    if order_item.asset and order_item.asset.unit else None
                )
            else:
                unit_name = (
                    order_item.item.unit.unit_name
                    if order_item.item and order_item.item.unit else None
                )

            db.session.add(GrnItem(
                grn_id=grn.id,
                order_item_id=order_item_id,
                is_asset=order_item.is_asset,
                item_code=order_item.item_code,
                asset_code=order_item.asset_code,
                unit=unit_name,
                grnl=generate_grnl_no(line_no),
                current_received_qty=current_received_qty,
                use_location=row.get("useLocation"),
                store_location=row.get("storeLocation"),
                **grn_line_tracking(grn.received_category, order_item, row,
                                    current_received_qty, used_serials),
            ))

        # ── clear reback timestamp if editing after reback ─────
        if grn.workflow_status == "Reback":
            grn.correction_sent_at = None

        grn.updated_by = user_id
        grn.updated_at = datetime.utcnow()

        db.session.commit()

        return res(
            "GRN updated successfully",
            {"grnId": grn.id, "grnNo": grn.grn_no, "attachedDoc": grn.attached_doc},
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
# 11. GRN HISTORY
# ══════════════════════════════════════════════════════════════════

def get_grn_history(grn_id):
    try:

        grn = GrnMaster.query.get(grn_id)

        if not grn:
            return res("GRN not found", [], 404)

        rows = get_history("goods_received_note", grn.id)

        data = []
        for row in rows:
            data.append({
                "id": row.id,
                "action": row.action,
                "level": row.level_no,
                "comments": row.comments,
                "actionBy": (
                    row.user.username if row.user else None
                ),
                "createdAt": (
                    row.created_at.strftime("%Y-%m-%d %H:%M:%S")
                    if row.created_at else None
                ),
            })

        steps = get_approval_steps(
            grn.project_code,
            "goods_received_note",
            grn,
            rows
        )

        return res("GRN history fetched", {
            "workflowStatus": grn.workflow_status,
            "currentLevel":   grn.current_level,
            "approvalSteps":  steps,
            "history":        data,
        }, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# GET FULL GRN DETAILS BY UUID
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


def get_grn_by_uuid(grn_uuid):
    try:
        grn = GrnMaster.query.filter_by(grn_uuid=grn_uuid).first()
        if not grn:
            return res("GRN not found", [], 404)

        # ── project ───────────────────────────────────────────────
        proj = grn.project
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
        if grn.order:
            order_info = {
                "orderId":  grn.order.id,
                "orderNo":  grn.order.order_no,
                "orderDate": _fmt_date(grn.order.order_date),
            }

        # ── vendor ────────────────────────────────────────────────
        vendor_info = None
        if grn.vendor:
            v = grn.vendor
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

        # ── items + GST breakup ───────────────────────────────────
        tracking = grn_tracking_out(grn)      # asset lines: batch / serial numbers
        items = []
        gst_slabs = defaultdict(lambda: {"qty": Decimal('0'), "basicAmount": Decimal('0'), "gstAmount": Decimal('0'), "totalAmount": Decimal('0'), "hsnSacCodes": set()})
        total_basic    = Decimal('0')
        total_gst      = Decimal('0')
        total_received = Decimal('0')

        for gi in grn.items:
            oi = gi.order_item
            item_name = hsn_sac = unit = None
            order_qty = 0.0
            rate = gst_pct = basic_amt = gst_amt = line_total = 0.0

            if oi:
                if oi.is_asset and oi.asset:
                    item_name = oi.asset.asset_name
                    hsn_sac   = oi.asset.hsn_sac if hasattr(oi.asset, "hsn_sac") else None
                    unit      = oi.asset.unit.unit_name if oi.asset.unit else None
                elif oi.item:
                    item_name = oi.item.item_name
                    hsn_sac   = oi.item.hsn_sac if hasattr(oi.item, "hsn_sac") else None
                    unit      = oi.item.unit.unit_name if oi.item.unit else None
                order_qty = Decimal(str(oi.qty or 0))
                rate      = Decimal(str(oi.rate or 0))      if hasattr(oi, "rate")      else Decimal('0')
                gst_pct   = Decimal(str(oi.gst_percent or 0)) if hasattr(oi, "gst_percent") else Decimal('0')

            recv_qty   = Decimal(str(gi.current_received_qty or 0))
            basic_amt  = recv_qty * rate
            gst_amt    = basic_amt * gst_pct / 100
            line_total = basic_amt + gst_amt

            total_basic    += basic_amt
            total_gst      += gst_amt
            total_received += recv_qty

            if gst_pct > 0 or basic_amt > 0:
                slab = gst_slabs[gst_pct]
                slab["qty"]         += recv_qty
                slab["basicAmount"] += basic_amt
                slab["gstAmount"]   += gst_amt
                slab["totalAmount"] += line_total
                if hsn_sac:
                    slab["hsnSacCodes"].add(hsn_sac)

            indent_no = None
            if oi and hasattr(oi, "indent_item") and oi.indent_item and oi.indent_item.indent:
                indent_no = oi.indent_item.indent.indent_no

            items.append({
                "grnItemId":          gi.id,
                "grnl":               gi.grnl,
                "orderItemId":        gi.order_item_id,
                "indentNo":           indent_no,
                "itemCode":           gi.asset_code if gi.is_asset else gi.item_code,
                "itemName":           item_name,
                "isAsset":            gi.is_asset,
                "hsnSac":             hsn_sac,
                "unit":               gi.unit or unit,
                "orderQty":           float(order_qty),
                "preReceivedQty":     float(gi.pre_received_qty or 0),
                "balanceQty":         float(gi.balance_qty or 0),
                "currentReceivedQty": float(gi.current_received_qty or 0),
                "rate":               float(rate),
                "basicAmount":        float(basic_amt),
                "gstPercent":         float(gst_pct),
                "gstAmount":          float(gst_amt),
                "lineTotal":          float(line_total),
                "useLocation":        gi.use_location,
                "storeLocation":      gi.store_location,
                "note":               gi.note,
                **tracking.get(gi.id, {}),
            })

        gst_breakup = []
        for pct, slab in sorted(gst_slabs.items()):
            gst_breakup.append({
                "gstPercent":  float(pct),
                "qty":         float(slab["qty"]),
                "basicAmount": float(slab["basicAmount"]),
                "gstAmount":   float(slab["gstAmount"]),
                "totalAmount": float(slab["totalAmount"]),
                "hsnSacCodes": sorted(slab["hsnSacCodes"]),
            })

        # ── history ───────────────────────────────────────────────
        history_rows = get_history("goods_received_note", grn.id)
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
            "uuid":              grn.grn_uuid,
            "grnId":             grn.id,
            "grnNo":             grn.grn_no,
            "grnDate":           _fmt_date(grn.grn_date),
            "workflowStatus":    grn.workflow_status,
            "status":            grn.status,
            "currentLevel":      grn.current_level,
            "locked":            grn.locked,

            "receivedCategory":    grn.received_category,
            "challanDate": _fmt_date_only(grn.challan_date),
            "itemCategory":        grn.item_category,
            "costHead":            grn.cost_head,
            "billingAddress":      grn.billing_address,
            "shippingAddress":     grn.shipping_address,
            "challanNo":           grn.challan_no,
            "partyBillNo":         grn.party_bill_no,
            "partyBillDate":       _fmt_date(grn.party_bill_date),
            "deliverVehicleNo":    grn.deliver_vehicle_no,
            "deliveredConcern":    grn.delivered_concern,
            "unloadingDatetime":   _fmt_date(grn.unloading_datetime),
            "physicallyVerifiedBy": grn.physically_verified_by,
            "attachedDoc":         grn.attached_doc,
            "pdfUrl":              grn.pdf_url,

            "company":           _company_info(),
            "project":           project_info,
            "order":             order_info,
            "vendor":            vendor_info,

            "createdBy":         _uname(grn.creator),
            "submittedBy":       _uname(grn.submitter),
            "approvedBy":        _uname(grn.approver),
            "rejectedBy":        _uname(grn.rejector),
            "updatedBy":         _uname(grn.updater),

            "createdAt":         _fmt_date(grn.created_at),
            "updatedAt":         _fmt_date(grn.updated_at),
            "submittedAt":       _fmt_date(grn.submitted_at),
            "finalApprovedAt":   _fmt_date(grn.final_approved_at),
            "rejectedAt":        _fmt_date(grn.rejected_at),

            "items":             items,
            "gstBreakup":        gst_breakup,
            "summary": {
                "totalItems":         len(items),
                "totalReceivedQty":   float(total_received),
                "totalBasicAmount":   float(total_basic),
                "totalGstAmount":     float(total_gst),
                "totalAmount":        float(total_basic + total_gst),
            },
            "history":           history,
        }

        return res("GRN details fetched", data, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


def get_grn_my_approval_status(grn_id, user_id):
    try:
        grn = GrnMaster.query.get(grn_id)
        if not grn:
            return res("GRN not found", [], 404)
        data = get_my_approval_status(grn.project_code, "goods_received_note", grn, user_id)
        return res("Approval status", data, 200)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


def delete_grn(grn_id):
    try:
        grn = locked(GrnMaster, grn_id)
        if not grn:
            return res("GRN not found", [], 404)
        if grn.locked:
            return res("Only draft GRN can be deleted", [], 400)
        if grn.workflow_status != "Draft":
            return res("Only draft GRN can be deleted", [], 400)
        from app.modules.finance.accounting.deletion_guard import check_posted_before_delete
        can_delete, msg = check_posted_before_delete("GrnMaster", grn_id)
        if not can_delete:
            return res(msg, [], 400)
        GrnItem.query.filter_by(grn_id=grn.id).delete()
        db.session.delete(grn)
        db.session.commit()
        from app.modules.delete_manager.service import auto_complete_check
        auto_complete_check("GRN", grn_id)
        return res("GRN deleted successfully", [], 200)
    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)

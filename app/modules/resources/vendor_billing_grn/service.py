from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from app.extensions import db
from app.utils.pagination import paginate_query
from datetime import datetime
from decimal import Decimal
import json

from app.models.orderMaster import OrderMaster, OrderItem
from app.models.grnMaster import GrnMaster, GrnItem
from app.models.bvsMaster import BvsMaster, BvsItem
from app.models.item import Item
from app.models.asset import Asset
from app.models.cc_code import CCCode
from app.response import res
from app.models.user import User
from app.modules.communication import whatsapp_events as wa
from app.utils.date_utils import parse_date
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
from app.utils.row_lock import locked

_MODULE = "billing_by_grn"


# ══════════════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════════════

def _item_display(oi):
    """Return (item_code, item_name, item_unit, is_asset) from an OrderItem."""
    if not oi:
        return None, None, None, False
    if oi.is_asset:
        return (
            oi.asset_code,
            oi.asset.asset_name if oi.asset else None,
            oi.asset.unit.unit_name if oi.asset and oi.asset.unit else None,
            True,
        )
    return (
        oi.item_code,
        oi.item.item_name if oi.item else None,
        oi.item.unit.unit_name if oi.item and oi.item.unit else None,
        False,
    )


def _fmt_date(d):
    if d is None:
        return None
    if isinstance(d, datetime):
        return d.strftime("%Y-%m-%d %H:%M")
    return d.strftime("%Y-%m-%d")


def _already_billed_qty(grn_item_id):
    """
    Sum of billing_qty for this grn_item across all non-rejected BVS.
    Draft BVS counts — reduces available qty.
    Rejected BVS does not count — qty is added back.
    """
    result = (
        db.session.query(
            func.coalesce(func.sum(BvsItem.billing_qty), 0)
        )
        .join(BvsMaster, BvsMaster.id == BvsItem.bvs_id)
        .filter(
            BvsItem.grn_item_id == grn_item_id,
            BvsMaster.workflow_status.notin_(("Rejected", "Cancelled"))
        )
        .scalar()
    )
    return Decimal(str(result or 0))


def _get_bvs_cc_summary(bvs_id):
    """
    CC code summary for a BVS.
    Runs two queries (normal items via Item, asset items via Asset) and merges.
    """
    from collections import defaultdict

    base_cols = (
        CCCode.cc_code,
        CCCode.cc_name,
        func.sum(BvsItem.amount).label("basic_amount"),
        func.sum(BvsItem.gst_amount).label("gst_amount"),
    )

    normal_rows = (
        db.session.query(*base_cols)
        .join(GrnItem,   GrnItem.id   == BvsItem.grn_item_id)
        .join(OrderItem, OrderItem.id == GrnItem.order_item_id)
        .join(Item,      Item.item_code == OrderItem.item_code)
        .join(CCCode,    CCCode.id == Item.cc_code_id)
        .filter(BvsItem.bvs_id == bvs_id, OrderItem.is_asset == False)
        .group_by(CCCode.cc_code, CCCode.cc_name)
        .all()
    )

    asset_rows = (
        db.session.query(*base_cols)
        .join(GrnItem,   GrnItem.id   == BvsItem.grn_item_id)
        .join(OrderItem, OrderItem.id == GrnItem.order_item_id)
        .join(Asset,     Asset.asset_code == OrderItem.asset_code)
        .join(CCCode,    CCCode.id == Asset.cc_code_id)
        .filter(BvsItem.bvs_id == bvs_id, OrderItem.is_asset == True)
        .group_by(CCCode.cc_code, CCCode.cc_name)
        .all()
    )

    totals = defaultdict(lambda: {"ccCode": None, "ccName": None, "basicAmount": 0.0, "gstAmount": 0.0})
    for row in normal_rows + asset_rows:
        t = totals[row.cc_code]
        t["ccCode"]       = row.cc_code
        t["ccName"]       = row.cc_name
        t["basicAmount"] += float(row.basic_amount or 0)
        t["gstAmount"]   += float(row.gst_amount   or 0)

    return [
        {**v, "totalAmount": v["basicAmount"] + v["gstAmount"]}
        for v in totals.values()
    ]


def generate_bvs_no():
    last = (
        db.session.query(BvsMaster.bvs_no)
        .order_by(BvsMaster.id.desc())
        .with_for_update()
        .first()
    )
    if last:
        try:
            last_serial = int(last[0])
        except Exception:
            last_serial = 840000
    else:
        last_serial = 840000
    return str(last_serial + 1)


# ══════════════════════════════════════════════════════════════════
# 1. GET ORDERS BY VENDOR  (filter panel — same logic as GRN)
# ══════════════════════════════════════════════════════════════════

def get_orders_by_vendor(data):
    """
    Filter approved orders for a vendor + project.
    Filters: receivedCategory (category_code), itemCategory (sub_code), costHead.
    Fallback: if receivedCategory provided but yields nothing → retry with
    itemCategory + costHead only.
    """
    try:

        vendor_id    = data.get("vendorId")
        project_code = data.get("projectCode")

        if not vendor_id:
            return res("vendorId required", [], 400)
        if not project_code:
            return res("projectCode required", [], 400)

        base_query = OrderMaster.query.filter(
            OrderMaster.vendor_id    == vendor_id,
            OrderMaster.project_code == project_code,
            OrderMaster.workflow_status == "Approved"
        )

        received_category = data.get("receivedCategory")
        item_category     = data.get("itemCategory")
        cost_head         = data.get("costHead")

        filtered_query = base_query
        if received_category:
            filtered_query = filtered_query.filter(
                OrderMaster.category_code == received_category
            )
        if item_category:
            filtered_query = filtered_query.filter(
                OrderMaster.sub_code == item_category
            )
        if cost_head:
            filtered_query = filtered_query.filter(
                OrderMaster.cost_head == cost_head
            )

        rows = filtered_query.order_by(OrderMaster.id.desc()).all()

        # if not rows and received_category:
        #     fallback_query = base_query
        #     if item_category:
        #         fallback_query = fallback_query.filter(
        #             OrderMaster.sub_code == item_category
        #         )
        #     if cost_head:
        #         fallback_query = fallback_query.filter(
        #             OrderMaster.cost_head == cost_head
        #         )
        #     rows = fallback_query.order_by(OrderMaster.id.desc()).all()

        result = []
        for row in rows:
            result.append({
                "id":             row.id,
                "orderNo":        row.order_no,
                "orderDate":      _fmt_date(row.order_date),
                "categoryCode":   row.category_code,
                "subCode":        row.sub_code,
                "costHead":       row.cost_head,
                "basicAmount":    float(row.basic_amount  or 0),
                "totalAmount":    float(row.total_amount  or 0),
                "workflowStatus": row.workflow_status,
            })

        return res("Orders fetched", result, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 2. GET GRNS BY ORDER  (BVS selection grid)
# ══════════════════════════════════════════════════════════════════

def get_grns_by_order(order_id):
    """
    Returns all approved GRNs for the given order_id.
    Each GRN contains its items with:
      - receivedQty  (original from GRN)
      - alreadyBilled (sum from non-rejected BVS)
      - availableQty  (receivedQty - alreadyBilled)
    Items with availableQty <= 0 are still returned (for visibility)
    but availableQty will be 0.
    """
    try:

        order = OrderMaster.query.get(order_id)
        if not order:
            return res("Order not found", [], 404)

        grns = GrnMaster.query.filter(
            GrnMaster.order_id       == order_id,
            GrnMaster.workflow_status == "Approved"
        ).order_by(GrnMaster.id.asc()).all()

        grn_list = []
        for grn in grns:

            items = []
            for gi in grn.items:

                oi             = gi.order_item
                already_billed = _already_billed_qty(gi.id)
                received_qty   = Decimal(str(gi.current_received_qty or 0))
                available_qty  = max(received_qty - already_billed, 0)

                rate        = Decimal(str(oi.rate        or 0)) if oi else Decimal('0')
                gst_percent = Decimal(str(oi.gst_percent or 0)) if oi else Decimal('0')

                item_code, item_name, item_unit, is_asset = _item_display(oi)

                items.append({
                    "grnItemId":     gi.id,
                    "grnl":          gi.grnl,
                    "itemCode":      item_code,
                    "itemName":      item_name,
                    "itemUnit":      item_unit,
                    "isAsset":       is_asset,
                    "note":          oi.custom_note if oi else None,
                    "receivedQty":   float(received_qty),
                    "alreadyBilled": float(already_billed),
                    "availableQty":  float(available_qty),
                    "billingQty":    0,
                    "rate":          float(rate),
                    "gstPercent":    float(gst_percent),
                    "useLocation":   gi.use_location,
                    "storeLocation": gi.store_location,
                })

            grn_list.append({
                "grnId":   grn.id,
                "grnNo":   grn.grn_no,
                "grnDate": _fmt_date(grn.grn_date),
                "items":   items,
            })

        data = {
            "orderId":         order.id,
            "orderNo":         order.order_no,
            "orderDate":       _fmt_date(order.order_date),
            "vendorId":        order.vendor_id,
            "partyName":       order.vendor.ledger_name        if order.vendor else None,
            "partyAddress":    order.vendor.registered_address if order.vendor else None,
            "partyGstn":       order.vendor.gstin              if order.vendor else None,
            "projectCode":     order.project_code,
            "site":            order.project_code,
            "billingAddress":  order.billing_address,
            "shippingAddress": order.shipping_address,
            "grns":            grn_list,
        }

        return res("GRNs fetched for order", data, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 3. CREATE BVS
# ══════════════════════════════════════════════════════════════════

def create_bvs(data, user_id):
    try:

        allowed = is_creator(
            data.get("projectCode"),
            _MODULE,
            user_id
        )
        if not allowed:
            return res("You are not BVS creator", [], 403)

        items = data.get("items", [])
        if isinstance(items, str):
            items = json.loads(items)

        if not items:
            return res("No items provided", [], 400)

        bvs_no = generate_bvs_no()

        bvs = BvsMaster(
            bvs_no          = bvs_no,
            bvs_date        = parse_date(data.get("bvsDate"), "bvsDate"),
            project_code    = data.get("projectCode"),
            vendor_id       = data.get("vendorId"),
            party_bill_no   = data.get("partyBillNo"),
            received_category=data.get("receivedCategory"),
            item_category = data.get("itemCategory"),
            cost_head = data.get("costHead"),

            party_date      = parse_date(data.get("partyDate"), "partyDate") or None,
            order_id        = data.get("orderId"),
            site            = data.get("site"),
            billing_address  = data.get("billingAddress"),
            shipping_address = data.get("shippingAddress"),
            workflow_status = "Draft",
            current_level   = 0,
            locked          = False,
            created_by      = user_id,
        )

        db.session.add(bvs)
        db.session.flush()

        total_basic = 0
        total_gst   = 0

        for row in items:

            grn_item_id = row.get("grnItemId")
            billing_qty = Decimal(str(row.get("billingQty") or 0))

            if billing_qty <= 0:
                db.session.rollback()
                return res(
                    f"Invalid billingQty for grnItemId {grn_item_id}",
                    [], 400
                )

            grn_item = GrnItem.query.get(grn_item_id)
            if not grn_item:
                db.session.rollback()
                return res(f"GRN item {grn_item_id} not found", [], 404)

            already_billed = _already_billed_qty(grn_item_id)
            available      = Decimal(str(grn_item.current_received_qty or 0)) - already_billed

            if billing_qty > available:
                db.session.rollback()
                return res(
                    f"Only {available} qty available for GRN item {grn_item_id}",
                    [], 400
                )

            # get rate & gst from order_item
            oi          = grn_item.order_item
            rate        = Decimal(str(oi.rate        or 0)) if oi else Decimal('0')
            gst_percent = Decimal(str(oi.gst_percent or 0)) if oi else Decimal('0')
            amount      = billing_qty * rate
            gst_amount  = (amount * gst_percent) / 100

            db.session.add(BvsItem(
                bvs_id      = bvs.id,
                grn_item_id = grn_item_id,
                billing_qty = billing_qty,
                rate        = rate,
                amount      = amount,
                gst_percent = gst_percent,
                gst_amount  = gst_amount,
            ))

            total_basic += amount
            total_gst   += gst_amount

        bvs.basic_amount = total_basic
        bvs.gst_amount   = total_gst
        bvs.total_amount = total_basic + total_gst

        db.session.commit()

        cc_summary = _get_bvs_cc_summary(bvs.id)

        return res(
            "BVS created",
            {
                "bvsId":     bvs.id,
                "bvsNo":     bvs.bvs_no,
                "ccSummary": cc_summary,
            },
            201
        )

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 4. BVS LIST
# ══════════════════════════════════════════════════════════════════

def get_bvs_list(data):
    try:

        if not data.get("projectCode"):
            return res("projectCode required", [], 400)

        query = BvsMaster.query.filter(
            BvsMaster.project_code == data.get("projectCode")
        )

        if data.get("vendorId"):
            query = query.filter(BvsMaster.vendor_id == data.get("vendorId"))

        if data.get("orderId"):
            query = query.filter(BvsMaster.order_id == data.get("orderId"))

        if data.get("workflowStatus"):
            query = query.filter(
                BvsMaster.workflow_status == data.get("workflowStatus")
            )

        if data.get("search"):
            query = query.filter(
                BvsMaster.bvs_no.ilike(f"%{data.get('search')}%")
            )

        rows = paginate_query(query.order_by(BvsMaster.id.desc()))[0]

        result = []
        for row in rows:
            result.append({
                "id":             row.id,
                "bvsNo":          row.bvs_no,
                "bvsDate":        _fmt_date(row.bvs_date),
                "projectCode":    row.project_code,
                "receivedCategory": row.received_category,
                "itemCategory": row.item_category,
                "costHead": row.cost_head,
                "orderNo":        row.order.order_no    if row.order  else None,
                "partyName":      row.vendor.ledger_name if row.vendor else None,
                "partyBillNo":    row.party_bill_no,
                "basicAmount":    float(row.basic_amount or 0),
                "totalAmount":    float(row.total_amount or 0),
                "workflowStatus": row.workflow_status,
            })

        return res("BVS list fetched", result, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 5. BVS DETAILS
# ══════════════════════════════════════════════════════════════════

def get_bvs_details(bvs_id):
    try:

        bvs = BvsMaster.query.get(bvs_id)
        if not bvs:
            return res("BVS not found", [], 404)

        items = []
        for bi in bvs.items:

            gi  = bi.grn_item
            oi  = gi.order_item if gi else None
            grn = gi.grn        if gi else None

            already_billed = _already_billed_qty(bi.grn_item_id)
            received_qty   = Decimal(str(gi.current_received_qty or 0)) if gi else Decimal('0')
            available_qty  = max(received_qty - already_billed, 0)

            item_code, item_name, item_unit, is_asset = _item_display(oi)

            items.append({
                "id":            bi.id,
                "grnItemId":     bi.grn_item_id,

                "grnNo":         grn.grn_no   if grn else None,
                "grnl":          gi.grnl      if gi  else None,
                "grnDate": _fmt_date(grn.grn_date) if grn else None,
                "itemCode":      item_code,
                "itemName":      item_name,
                "itemUnit":      item_unit,
                "isAsset":       is_asset,
                "note":          oi.custom_note if oi else None,
                "receivedQty":   float(received_qty),
                "alreadyBilled": float(already_billed),
                "availableQty":  float(available_qty),
                "billingQty":    float(bi.billing_qty or 0),
                "rate":          float(bi.rate        or 0),
                "amount":        float(bi.amount      or 0),
                "gstPercent":    float(bi.gst_percent or 0),
                "gstAmount":     float(bi.gst_amount  or 0),
            })

        cc_summary = _get_bvs_cc_summary(bvs.id)

        data = {
            "id":              bvs.id,
            "bvsNo":           bvs.bvs_no,
            "bvsDate":         _fmt_date(bvs.bvs_date),
            "projectCode":     bvs.project_code,
            "vendorId":        bvs.vendor_id,
            "receivedCategory": bvs.received_category,
            "itemCategory": bvs.item_category,
            "costHead": bvs.cost_head,
            "partyName":       bvs.vendor.ledger_name        if bvs.vendor else None,
            "partyAddress":    bvs.vendor.registered_address if bvs.vendor else None,
            "partyGstn":       bvs.vendor.gstin              if bvs.vendor else None,
            "partyBillNo":     bvs.party_bill_no,
            "partyDate":       _fmt_date(bvs.party_date),
            "orderId":         bvs.order_id,
            "orderNo":         bvs.order.order_no   if bvs.order else None,
            "orderDate":       _fmt_date(bvs.order.order_date) if bvs.order else None,
            "site":            bvs.site,
            "billingAddress":  bvs.billing_address,
            "shippingAddress": bvs.shipping_address,
            "basicAmount":     float(bvs.basic_amount or 0),
            "gstAmount":       float(bvs.gst_amount   or 0),
            "totalAmount":     float(bvs.total_amount  or 0),
            "workflowStatus":  bvs.workflow_status,
            "currentLevel":    bvs.current_level,
            "locked":          bvs.locked,
            "items":           items,
            "ccSummary":       cc_summary,
        }

        return res("BVS details fetched", data, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 6. EDIT BVS
# ══════════════════════════════════════════════════════════════════

def edit_bvs(bvs_id, data, user_id):
    try:

        bvs = locked(BvsMaster, bvs_id)
        if not bvs:
            return res("BVS not found", [], 404)

        if bvs.locked:
            return res("BVS cannot be edited", [], 400)

        if bvs.workflow_status not in ["Draft", "Reback"]:
            return res("Only Draft or Reback BVS can be edited", [], 400)

        allowed = is_creator(bvs.project_code, _MODULE, user_id)
        if not allowed:
            return res("You are not BVS creator", [], 403)

        items = data.get("items", [])
        if isinstance(items, str):
            items = json.loads(items)

        if not items:
            return res("Items required", [], 400)

        # update header
        if data.get("bvsDate"):
            bvs.bvs_date = parse_date(data.get("bvsDate"), "bvsDate")
        if data.get("vendorId"):
            bvs.vendor_id = data.get("vendorId")
        if data.get("partyBillNo"):
            bvs.party_bill_no = data.get("partyBillNo")
        if data.get("partyDate"):
            bvs.party_date = parse_date(data.get("partyDate"), "partyDate") or None
        if data.get("orderId"):
            bvs.order_id = data.get("orderId")
        if data.get("site"):
            bvs.site = data.get("site")
        if data.get("billingAddress"):
            bvs.billing_address = data.get("billingAddress")
        if data.get("shippingAddress"):
            bvs.shipping_address = data.get("shippingAddress")

        # wipe old items & rebuild
        BvsItem.query.filter_by(bvs_id=bvs.id).delete()
        db.session.flush()

        total_basic = 0
        total_gst   = 0

        for row in items:

            grn_item_id = row.get("grnItemId")
            billing_qty = Decimal(str(row.get("billingQty") or 0))

            if billing_qty <= 0:
                db.session.rollback()
                return res(
                    f"Invalid billingQty for grnItemId {grn_item_id}",
                    [], 400
                )

            grn_item = GrnItem.query.get(grn_item_id)
            if not grn_item:
                db.session.rollback()
                return res(f"GRN item {grn_item_id} not found", [], 404)

            # items wiped above so _already_billed excludes this BVS
            already_billed = _already_billed_qty(grn_item_id)
            available      = Decimal(str(grn_item.current_received_qty or 0)) - already_billed

            if billing_qty > available:
                db.session.rollback()
                return res(
                    f"Only {available} qty available for GRN item {grn_item_id}",
                    [], 400
                )

            oi          = grn_item.order_item
            rate        = Decimal(str(oi.rate        or 0)) if oi else Decimal('0')
            gst_percent = Decimal(str(oi.gst_percent or 0)) if oi else Decimal('0')
            amount      = billing_qty * rate
            gst_amount  = (amount * gst_percent) / 100

            db.session.add(BvsItem(
                bvs_id      = bvs.id,
                grn_item_id = grn_item_id,
                billing_qty = billing_qty,
                rate        = rate,
                amount      = amount,
                gst_percent = gst_percent,
                gst_amount  = gst_amount,
            ))

            total_basic += amount
            total_gst   += gst_amount

        bvs.basic_amount = total_basic
        bvs.gst_amount   = total_gst
        bvs.total_amount = total_basic + total_gst

        if bvs.workflow_status == "Reback":
            bvs.correction_sent_at = None

        bvs.updated_by = user_id
        bvs.updated_at = datetime.utcnow()

        db.session.commit()

        cc_summary = _get_bvs_cc_summary(bvs.id)

        return res(
            "BVS updated successfully",
            {
                "bvsId":     bvs.id,
                "bvsNo":     bvs.bvs_no,
                "ccSummary": cc_summary,
            },
            200
        )

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 7. SUBMIT BVS
# ══════════════════════════════════════════════════════════════════

def submit_bvs(bvs_id, submitted_by=None):
    try:

        bvs = locked(BvsMaster, bvs_id)
        if not bvs:
            return res("BVS not found", [], 404)

        if bvs.workflow_status not in ["Draft", "Reback"]:
            return res("BVS already submitted", [], 400)

        if not bvs.items:
            return res("BVS has no items", [], 400)

        if bvs.workflow_status == "Reback":
            bvs.current_level = 0

        first_level = get_first_approver(bvs.project_code, _MODULE)

        if not first_level:
            bvs.workflow_status   = "Approved"
            bvs.locked            = True
            bvs.approved_by       = submitted_by
            bvs.submitted_at      = datetime.utcnow()
            bvs.final_approved_at = datetime.utcnow()
        else:
            bvs.workflow_status = f"Pending_L{first_level.level_no}"
            bvs.current_level   = first_level.level_no
            bvs.locked          = True
            bvs.submitted_at    = datetime.utcnow()

        create_history(
            project_code = bvs.project_code,
            module_code  = _MODULE,
            record_id    = bvs.id,
            level_no     = bvs.current_level,
            action       = "SUBMIT",
            action_by    = submitted_by
        )

        bvs.submitted_by = submitted_by
        bvs.updated_by   = submitted_by
        bvs.updated_at   = datetime.utcnow()

        db.session.commit()

        try:
            submitter = User.query.get(submitted_by)
            submitter_name = submitter.username if submitter else str(submitted_by)
            if first_level:
                wa.on_submit(
                    module_code="bvs",
                    doc_no=bvs.bvs_no,
                    uuid=str(bvs.id),
                    project_code=bvs.project_code,
                    submitter_name=submitter_name,
                    approver_user=first_level.user,
                    current_level=first_level.level_no,
                    record_id=bvs.id,
                )
        except Exception:
            pass

        return res(
            "BVS submitted successfully",
            {
                "bvsId":          bvs.id,
                "bvsNo":          bvs.bvs_no,
                "workflowStatus": bvs.workflow_status,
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
# 8. APPROVE BVS
# ══════════════════════════════════════════════════════════════════

def approve_bvs(bvs_id, approved_by=None, comments=None):
    try:

        bvs = locked(BvsMaster, bvs_id)
        if not bvs:
            return res("BVS not found", [], 404)

        if not bvs.workflow_status.startswith("Pending"):
            return res("BVS not pending", [], 400)

        allowed = is_current_approver(
            bvs.project_code, _MODULE, bvs.current_level, approved_by
        )
        if not allowed:
            return res("You are not current approver", [], 403)

        gap = get_gap_level(bvs.project_code, _MODULE, bvs.current_level)
        if gap:
            return res(f"L{gap} is not assigned. Please assign it before approving.", [], 400)

        next_level = get_next_approver(
            bvs.project_code, _MODULE, bvs.current_level
        )

        if next_level:
            create_history(
                project_code = bvs.project_code,
                module_code  = _MODULE,
                record_id    = bvs.id,
                level_no     = bvs.current_level,
                action       = "APPROVE",
                action_by    = approved_by,
                comments     = comments
            )
            bvs.current_level   = next_level.level_no
            bvs.workflow_status = f"Pending_L{next_level.level_no}"
        else:
            create_history(
                project_code = bvs.project_code,
                module_code  = _MODULE,
                record_id    = bvs.id,
                level_no     = bvs.current_level,
                action       = "FINAL_APPROVE",
                action_by    = approved_by,
                comments     = comments
            )
            bvs.workflow_status   = "Approved"
            bvs.locked            = True
            bvs.approved_by       = approved_by
            bvs.final_approved_at = datetime.utcnow()

        bvs.updated_by = approved_by
        bvs.updated_at = datetime.utcnow()

        db.session.commit()

        try:
            approver_user = User.query.get(approved_by)
            approver_name = approver_user.username if approver_user else str(approved_by)
            if next_level:
                wa.on_approve(
                    module_code="bvs",
                    doc_no=bvs.bvs_no,
                    uuid=str(bvs.id),
                    project_code=bvs.project_code,
                    approver_name=approver_name,
                    prev_level=bvs.current_level,
                    next_approver_user=next_level.user,
                    next_level=next_level.level_no,
                    record_id=bvs.id,
                )
            else:
                creator_user = User.query.get(bvs.created_by)
                wa.on_final_approve(
                    module_code="bvs",
                    doc_no=bvs.bvs_no,
                    uuid=str(bvs.id),
                    project_code=bvs.project_code,
                    approver_name=approver_name,
                    creator_user=creator_user,
                    record_id=bvs.id,
                )
        except Exception:
            pass

        return res(
            "BVS approved successfully",
            {
                "bvsId":          bvs.id,
                "workflowStatus": bvs.workflow_status,
                "currentLevel":   bvs.current_level,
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
# 9. REBACK BVS
# ══════════════════════════════════════════════════════════════════

def reback_bvs(bvs_id, reback_by=None, comments=None):
    try:

        bvs = locked(BvsMaster, bvs_id)
        if not bvs:
            return res("BVS not found", [], 404)

        if not bvs.workflow_status.startswith("Pending"):
            return res("BVS not pending", [], 400)

        if not comments:
            return res("Comments required", [], 400)

        allowed = is_current_approver(
            bvs.project_code, _MODULE, bvs.current_level, reback_by
        )
        if not allowed:
            return res("You are not current approver", [], 403)

        bvs.workflow_status    = "Reback"
        bvs.locked             = False
        bvs.correction_sent_at = datetime.utcnow()
        bvs.updated_by         = reback_by
        bvs.updated_at         = datetime.utcnow()

        create_history(
            project_code = bvs.project_code,
            module_code  = _MODULE,
            record_id    = bvs.id,
            level_no     = bvs.current_level,
            action       = "REBACK",
            action_by    = reback_by,
            comments     = comments
        )

        db.session.commit()

        try:
            reback_user = User.query.get(reback_by)
            reback_name = reback_user.username if reback_user else str(reback_by)
            creator_user = User.query.get(bvs.created_by)
            wa.on_reback(
                module_code="bvs",
                doc_no=bvs.bvs_no,
                uuid=str(bvs.id),
                project_code=bvs.project_code,
                approver_name=reback_name,
                creator_user=creator_user,
                comments=comments,
                record_id=bvs.id,
            )
        except Exception:
            pass

        return res(
            "BVS sent for correction",
            {"bvsId": bvs.id, "workflowStatus": bvs.workflow_status},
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
# 10. REJECT BVS
# ══════════════════════════════════════════════════════════════════

def reject_bvs(bvs_id, rejected_by=None, comments=None):
    try:

        bvs = locked(BvsMaster, bvs_id)
        if not bvs:
            return res("BVS not found", [], 404)

        if not bvs.workflow_status.startswith("Pending"):
            return res("BVS not pending", [], 400)

        if not comments:
            return res("Comments required", [], 400)

        allowed = is_current_approver(
            bvs.project_code, _MODULE, bvs.current_level, rejected_by
        )
        if not allowed:
            return res("You are not current approver", [], 403)

        bvs.workflow_status = "Rejected"
        bvs.locked          = True
        bvs.rejected_at     = datetime.utcnow()
        bvs.rejected_by     = rejected_by
        bvs.status          = "Inactive"
        bvs.updated_by      = rejected_by
        bvs.updated_at      = datetime.utcnow()

        create_history(
            project_code = bvs.project_code,
            module_code  = _MODULE,
            record_id    = bvs.id,
            level_no     = bvs.current_level,
            action       = "REJECT",
            action_by    = rejected_by,
            comments     = comments
        )

        db.session.commit()

        try:
            rejected_user = User.query.get(rejected_by)
            rejected_name = rejected_user.username if rejected_user else str(rejected_by)
            creator_user = User.query.get(bvs.created_by)
            wa.on_reject(
                module_code="bvs",
                doc_no=bvs.bvs_no,
                uuid=str(bvs.id),
                project_code=bvs.project_code,
                approver_name=rejected_name,
                creator_user=creator_user,
                comments=comments,
                record_id=bvs.id,
            )
        except Exception:
            pass

        return res(
            "BVS rejected",
            {"bvsId": bvs.id, "workflowStatus": bvs.workflow_status},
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
# 11. BVS HISTORY
# ══════════════════════════════════════════════════════════════════

def get_bvs_history(bvs_id):
    try:

        bvs = BvsMaster.query.get(bvs_id)
        if not bvs:
            return res("BVS not found", [], 404)

        rows = get_history(_MODULE, bvs.id)

        data = []
        for row in rows:
            data.append({
                "id":        row.id,
                "action":    row.action,
                "level":     row.level_no,
                "comments":  row.comments,
                "actionBy":  row.user.username if row.user else None,
                "createdAt": (
                    row.created_at.strftime("%Y-%m-%d %H:%M:%S")
                    if row.created_at else None
                ),
            })

        steps = get_approval_steps(
            bvs.project_code,
            _MODULE,
            bvs,
            rows
        )

        return res("BVS history fetched", {
            "workflowStatus": bvs.workflow_status,
            "currentLevel":   bvs.current_level,
            "approvalSteps":  steps,
            "history":        data,
        }, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


def get_bvs_my_approval_status(bvs_id, user_id):
    try:
        bvs = BvsMaster.query.get(bvs_id)
        if not bvs:
            return res("BVS not found", [], 404)
        data = get_my_approval_status(bvs.project_code, _MODULE, bvs, user_id)
        return res("Approval status", data, 200)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


def delete_bvs(bvs_id):
    try:
        bvs = locked(BvsMaster, bvs_id)
        if not bvs:
            return res("BVS not found", [], 404)
        if bvs.locked:
            return res("Only draft BVS can be deleted", [], 400)
        BvsItem.query.filter_by(bvs_id=bvs.id).delete()
        db.session.delete(bvs)
        db.session.commit()
        from app.modules.delete_manager.service import auto_complete_check
        auto_complete_check("BVS", bvs_id)
        return res("BVS deleted successfully", [], 200)
    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)

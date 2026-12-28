from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from app.extensions import db
from app.utils.pagination import paginate_query
from datetime import datetime
from decimal import Decimal
import json
import uuid as _uuid_lib

from app.models.brrMaster import BrrMaster
from app.models.orderMaster import OrderMaster, OrderItem
from app.models.ORDER_projectwork import ProjectWorkOrderMaster, ProjectWorkOrderItem
from app.models.grnMaster import GrnMaster, GrnItem
from app.models.srnMaster import SrnMaster, SrnItem
from app.models.brbMaster import BrbMaster, BrbItem
from app.models.item import Item
from app.models.cc_code import CCCode
from app.models.category_group import CategoryMaster
from app.response import res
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
from app.modules.billing.constants import (
    get_billing_type,
    get_module_code,
)
from app.alias_helper import get_approval_module
from app.models.user import User
from app.modules.communication import whatsapp_events as wa
from app.utils.date_utils import parse_date


# ══════════════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════════════

def _fmt_date(d):
    if d is None:
        return None
    if isinstance(d, datetime):
        return d.strftime("%Y-%m-%d %H:%M")
    return d.strftime("%Y-%m-%d")


def _already_billed_grn(grn_item_id):
    result = (
        db.session.query(func.coalesce(func.sum(BrbItem.billing_qty), 0))
        .join(BrbMaster, BrbMaster.id == BrbItem.brb_id)
        .filter(
            BrbItem.grn_item_id == grn_item_id,
            BrbMaster.workflow_status.notin_(("Rejected", "Cancelled"))
        )
        .scalar()
    )
    return Decimal(str(result or 0))


_QTY_STEP = Decimal("0.0001")   # brb_items.billing_qty is Numeric(17, 4)


def _qty_str(d):
    """Decimal → plain string without trailing zeros or exponent (10, 5.5)."""
    return format(Decimal(d).normalize(), "f")


def _locked_grn_item(grn_item_id):
    """Fetch a GRN line with a row lock so two bills saved at the same moment
    cannot both claim the same remaining qty (partial billing)."""
    return GrnItem.query.filter(GrnItem.id == grn_item_id).with_for_update(of=GrnItem).first()


def _locked_srn_item(srn_item_id):
    return SrnItem.query.filter(SrnItem.id == srn_item_id).with_for_update(of=SrnItem).first()


def _already_billed_srn(srn_item_id):
    result = (
        db.session.query(func.coalesce(func.sum(BrbItem.billing_qty), 0))
        .join(BrbMaster, BrbMaster.id == BrbItem.brb_id)
        .filter(
            BrbItem.srn_item_id == srn_item_id,
            BrbMaster.workflow_status.notin_(("Rejected", "Cancelled"))
        )
        .scalar()
    )
    return Decimal(str(result or 0))


def _brr_billed_amount(brr_id, exclude_brb_id=None):
    """Total non-rejected BRB billing amount under a BRR."""
    q = (
        db.session.query(func.coalesce(func.sum(BrbMaster.total_amount), 0))
        .filter(BrbMaster.brr_id == brr_id, BrbMaster.workflow_status.notin_(("Rejected", "Cancelled")))
    )
    if exclude_brb_id:
        q = q.filter(BrbMaster.id != exclude_brb_id)
    return Decimal(str(q.scalar() or 0))


def _cc_summary(brb_id, billing_type):
    if billing_type == "GRN":
        rows = (
            db.session.query(
                CCCode.cc_code,
                CCCode.cc_name,
                func.sum(BrbItem.amount).label("basic_amount"),
                func.sum(BrbItem.gst_amount).label("gst_amount"),
            )
            .join(GrnItem,   GrnItem.id   == BrbItem.grn_item_id)
            .join(OrderItem, OrderItem.id == GrnItem.order_item_id)
            .join(Item,      Item.item_code == OrderItem.item_code)
            .join(CCCode,    CCCode.id == Item.cc_code_id)
            .filter(BrbItem.brb_id == brb_id)
            .group_by(CCCode.cc_code, CCCode.cc_name)
            .all()
        )
    else:
        rows = (
            db.session.query(
                CCCode.cc_code,
                CCCode.cc_name,
                func.sum(BrbItem.amount).label("basic_amount"),
                func.sum(BrbItem.gst_amount).label("gst_amount"),
            )
            .join(SrnItem,              SrnItem.id              == BrbItem.srn_item_id)
            .join(ProjectWorkOrderItem, ProjectWorkOrderItem.id == SrnItem.pw_order_item_id)
            .join(Item,                 Item.item_code          == ProjectWorkOrderItem.item_code)
            .join(CCCode,               CCCode.id               == Item.cc_code_id)
            .filter(BrbItem.brb_id == brb_id)
            .group_by(CCCode.cc_code, CCCode.cc_name)
            .all()
        )

    return [
        {
            "ccCode":      r.cc_code,
            "ccName":      r.cc_name,
            "basicAmount": float(r.basic_amount or 0),
            "gstAmount":   float(r.gst_amount   or 0),
            "totalAmount": float((r.basic_amount or 0) + (r.gst_amount or 0)),
        }
        for r in rows
    ]


def _generate_brb_no():
    last = (
        db.session.query(BrbMaster.brb_no)
        .order_by(BrbMaster.id.desc())
        .with_for_update()
        .first()
    )
    if last:
        try:
            last_serial = int(last[0])
        except Exception:
            last_serial = 910000
    else:
        last_serial = 910000
    return str(last_serial + 1)


def _get_order_and_vendor(brr, billing_type):
    """Returns (order, vendor) by traversing the BRR chain."""
    if billing_type == "GRN":
        order  = brr.order
        vendor = order.vendor if order else None
    else:
        order  = brr.pw_order
        vendor = order.vendor if order else None
    return order, vendor


def _resolve_item_category(billing_type, order):
    """Return list of category NAMES for itemCategory field."""
    if not order:
        return []
    if billing_type == "GRN":
        if order.sub_category:
            return [order.sub_category.category_name]
        return [order.sub_code] if order.sub_code else []
    else:  # SRN
        try:
            codes = json.loads(order.sub_codes) if order.sub_codes else []
        except Exception:
            codes = []
        if not codes:
            return []
        rows = CategoryMaster.query.filter(CategoryMaster.fixed_code.in_(codes)).all()
        name_map = {r.fixed_code: r.category_name for r in rows}
        return [name_map.get(c, c) for c in codes]


# ══════════════════════════════════════════════════════════════════
# 1. GET ITEMS BY BRR  (selection grid)
# ══════════════════════════════════════════════════════════════════

def get_items_by_brr(brr_id):
    try:
        brr = BrrMaster.query.get(brr_id)
        if not brr:
            return res("BRR not found", [], 404)

        billing_type = get_billing_type(brr.order_category)
        if not billing_type:
            return res(f"Unknown order category: {brr.order_category}", [], 400)

        order, vendor = _get_order_and_vendor(brr, billing_type)
        if not order:
            return res("BRR has no order linked", [], 400)

        brr_total    = Decimal(str(brr.total_amount or 0))
        billed_total = _brr_billed_amount(brr_id)
        remaining    = max(brr_total - billed_total, 0)

        base = {
            # BRR
            "brrId":             brr.id,
            "brrNo":             brr.brr_no,
            "brrDate":           _fmt_date(brr.brr_date),
            "brrPartyBillNo":    brr.party_bill_no,
            "brrPartyDate":      _fmt_date(brr.party_date),
            "brrBasicAmount":    float(brr.basic_amount or 0),
            "brrGstAmount":      float(brr.gst_amount   or 0),
            "brrTotal":          float(brr_total),
            "brrWorkflowStatus": brr.workflow_status,
            "orderCategory":     brr.order_category,
            "billingType":       billing_type,
            "itemCategory":      _resolve_item_category(billing_type, order),
            "billedSoFar":       billed_total,
            "remainingAmount":   remaining,

            # Order header
            "orderId":          order.id,
            "orderNo":          order.order_no,
            "orderDate":        _fmt_date(order.order_date),
            "orderBasicAmount": float(order.basic_amount or 0),
            "orderTotalAmount": float(order.total_amount  or 0),
            "projectCode":      order.project_code,
            "site":             order.project_code,
            "billingAddress":   order.billing_address,
            "shippingAddress":  order.shipping_address,

            # Order extras
            "costHead":     order.cost_head,

            # Vendor
            "vendorId":     order.vendor_id,
            "partyName":    vendor.ledger_name        if vendor else None,
            "partyAddress": vendor.registered_address if vendor else None,
            "partyGstn":    vendor.gstin              if vendor else None,
        }

        if billing_type == "GRN":
            grns = GrnMaster.query.filter(
                GrnMaster.order_id        == order.id,
                GrnMaster.workflow_status == "Approved"
            ).order_by(GrnMaster.id.asc()).all()

            grn_list = []
            for grn in grns:
                items = []
                for gi in grn.items:
                    oi             = gi.order_item
                    already_billed = _already_billed_grn(gi.id)
                    received_qty   = Decimal(str(gi.current_received_qty or 0))
                    available_qty  = max(received_qty - already_billed, 0)
                    items.append({
                        "grnItemId":     gi.id,
                        "grnl":          gi.grnl,
                        "itemCode":      oi.item_code if oi else None,
                        "itemName":      oi.item.item_name if oi and oi.item else None,
                        "itemUnit":      (oi.item.unit.unit_name if oi and oi.item and oi.item.unit else None),
                        "note":          oi.custom_note if oi else None,
                        "receivedQty":   float(received_qty),
                        "alreadyBilled": float(already_billed),
                        "availableQty":  float(available_qty),
                        "billingQty":    0,
                        "rate":          float(oi.rate        or 0) if oi else 0,
                        "gstPercent":    float(oi.gst_percent or 0) if oi else 0,
                        "useLocation":   gi.use_location,
                        "storeLocation": gi.store_location,
                    })
                grn_list.append({
                    "grnId":   grn.id,
                    "grnNo":   grn.grn_no,
                    "grnDate": _fmt_date(grn.grn_date),
                    "items":   items,
                })
            base["grns"] = grn_list

        else:
            srns = SrnMaster.query.filter(
                SrnMaster.order_id        == order.id,
                SrnMaster.workflow_status == "Approved"
            ).order_by(SrnMaster.id.asc()).all()

            try:
                sub_codes_list = json.loads(order.sub_codes) if order.sub_codes else []
            except Exception:
                sub_codes_list = []

            base["subCategoryCodes"] = sub_codes_list

            srn_list = []
            for srn in srns:
                items = []
                for si in srn.items:
                    oi             = si.pw_order_item
                    already_billed = _already_billed_srn(si.id)
                    received_qty   = Decimal(str(si.current_received_qty or 0))
                    available_qty  = max(received_qty - already_billed, 0)
                    items.append({
                        "srnItemId":     si.id,
                        "srnl":          si.srnl,
                        "itemCode":      oi.item_code if oi else None,
                        "itemName":      oi.item.item_name if oi and oi.item else None,
                        "itemUnit":      (oi.item.unit.unit_name if oi and oi.item and oi.item.unit else None),
                        "note":          oi.custom_note if oi else None,
                        "receivedQty":   float(received_qty),
                        "alreadyBilled": float(already_billed),
                        "availableQty":  float(available_qty),
                        "billingQty":    0,
                        "rate":          float(oi.rate        or 0) if oi else 0,
                        "gstPercent":    float(oi.gst_percent or 0) if oi else 0,
                        "useLocation":   si.use_location,
                        "storeLocation": si.store_location,
                    })
                srn_list.append({
                    "srnId":   srn.id,
                    "srnNo":   srn.srn_no,
                    "srnDate": _fmt_date(srn.srn_date),
                    "items":   items,
                })
            base["srns"] = srn_list

        return res("Items fetched for BRR", base, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 2. CREATE BRB
# ══════════════════════════════════════════════════════════════════

def create_brb(data, user_id):
    try:
        brr_id = data.get("brrId")
        if not brr_id:
            return res("brrId required", [], 400)

        brr = BrrMaster.query.get(brr_id)
        if not brr:
            return res("BRR not found", [], 404)

        # 1 BRR → 1 BRB only. Block if a non-Rejected BRB already exists.
        existing_brb = BrbMaster.query.filter(
            BrbMaster.brr_id == int(brr_id),
            BrbMaster.workflow_status.notin_(("Rejected", "Cancelled")),
        ).first()
        if existing_brb:
            return res(
                f"A billing record ({existing_brb.brb_no}) already exists for this BRR "
                f"with status '{existing_brb.workflow_status}'. "
                "Only one billing record per BRR is allowed.",
                [], 400,
            )

        billing_type = get_billing_type(brr.order_category)
        if not billing_type:
            return res(f"Unknown order category: {brr.order_category}", [], 400)

        order, _ = _get_order_and_vendor(brr, billing_type)
        if not order:
            return res("BRR has no order linked", [], 400)

        allowed = is_creator(data.get("projectCode"), get_approval_module(get_module_code(billing_type)), user_id)
        if not allowed:
            return res("You are not authorised to create billing", [], 403)

        items = data.get("items", [])
        if isinstance(items, str):
            items = json.loads(items)
        if not items:
            return res("No items provided", [], 400)

        # item_category derived from order FK
        if billing_type == "GRN":
            cat_list = [order.sub_code] if order.sub_code else []
        else:  # SRN
            try:
                cat_list = json.loads(order.sub_codes) if order.sub_codes else []
            except Exception:
                cat_list = []

        brb = BrbMaster(
            brb_no        = _generate_brb_no(),
            brb_date      = parse_date(data.get("brbDate"), "brbDate"),
            brb_uuid      = str(_uuid_lib.uuid4()),
            project_code  = data.get("projectCode"),
            brr_id        = brr_id,
            billing_type  = billing_type,
            vendor_id     = order.vendor_id,
            order_id      = order.id,
            item_category = json.dumps(cat_list) if cat_list else None,
            cost_head     = order.cost_head,
            party_bill_no = brr.party_bill_no,
            party_date    = brr.party_date,
            workflow_status = "Draft",
            current_level   = 0,
            locked          = False,
            created_by      = user_id,
        )

        db.session.add(brb)
        db.session.flush()

        total_basic = 0
        total_gst   = 0

        if billing_type == "GRN":
            seen_ids = set()
            for row in items:
                grn_item_id = row.get("grnItemId")
                billing_qty = Decimal(str(row.get("billingQty") or 0))

                if billing_qty <= 0:
                    db.session.rollback()
                    return res(f"Invalid billingQty for grnItemId {grn_item_id}", [], 400)
                if billing_qty != billing_qty.quantize(_QTY_STEP):
                    db.session.rollback()
                    return res(f"Billing qty for GRN item {grn_item_id} allows at most 4 decimals", [], 400)
                if str(grn_item_id) in seen_ids:
                    db.session.rollback()
                    return res(f"GRN item {grn_item_id} is added more than once", [], 400)
                seen_ids.add(str(grn_item_id))

                gi = _locked_grn_item(grn_item_id)
                if not gi:
                    db.session.rollback()
                    return res(f"GRN item {grn_item_id} not found", [], 404)

                already = _already_billed_grn(grn_item_id)
                available = Decimal(str(gi.current_received_qty or 0)) - already
                if billing_qty > available:
                    db.session.rollback()
                    return res(
                        f"Billing qty {_qty_str(billing_qty)} exceeds remaining qty "
                        f"{_qty_str(max(available, 0))} for GRN item {grn_item_id}",
                        [], 400,
                    )

                oi         = gi.order_item
                rate        = Decimal(str(oi.rate        or 0)) if oi else Decimal('0')
                gst_percent = Decimal(str(oi.gst_percent or 0)) if oi else Decimal('0')
                amount      = billing_qty * rate
                gst_amount  = (amount * gst_percent) / 100

                db.session.add(BrbItem(
                    brb_id      = brb.id,
                    grn_id      = gi.grn_id,
                    grn_item_id = grn_item_id,
                    billing_qty = billing_qty,
                    rate        = rate,
                    amount      = amount,
                    gst_percent = gst_percent,
                    gst_amount  = gst_amount,
                ))
                total_basic += amount
                total_gst   += gst_amount

        else:
            seen_ids = set()
            for row in items:
                srn_item_id = row.get("srnItemId")
                billing_qty = Decimal(str(row.get("billingQty") or 0))

                if billing_qty <= 0:
                    db.session.rollback()
                    return res(f"Invalid billingQty for srnItemId {srn_item_id}", [], 400)
                if billing_qty != billing_qty.quantize(_QTY_STEP):
                    db.session.rollback()
                    return res(f"Billing qty for SRN item {srn_item_id} allows at most 4 decimals", [], 400)
                if str(srn_item_id) in seen_ids:
                    db.session.rollback()
                    return res(f"SRN item {srn_item_id} is added more than once", [], 400)
                seen_ids.add(str(srn_item_id))

                si = _locked_srn_item(srn_item_id)
                if not si:
                    db.session.rollback()
                    return res(f"SRN item {srn_item_id} not found", [], 404)

                already   = _already_billed_srn(srn_item_id)
                available = Decimal(str(si.current_received_qty or 0)) - already
                if billing_qty > available:
                    db.session.rollback()
                    return res(
                        f"Billing qty {_qty_str(billing_qty)} exceeds remaining qty "
                        f"{_qty_str(max(available, 0))} for SRN item {srn_item_id}",
                        [], 400,
                    )

                oi          = si.pw_order_item
                rate        = Decimal(str(oi.rate        or 0)) if oi else Decimal('0')
                gst_percent = Decimal(str(oi.gst_percent or 0)) if oi else Decimal('0')
                amount      = billing_qty * rate
                gst_amount  = (amount * gst_percent) / 100

                db.session.add(BrbItem(
                    brb_id      = brb.id,
                    srn_id      = si.srn_id,
                    srn_item_id = srn_item_id,
                    billing_qty = billing_qty,
                    rate        = rate,
                    amount      = amount,
                    gst_percent = gst_percent,
                    gst_amount  = gst_amount,
                ))
                total_basic += amount
                total_gst   += gst_amount

        new_total       = total_basic + total_gst
        brr_total       = Decimal(str(brr.total_amount or 0))
        existing_billed = _brr_billed_amount(brr_id)

        if brr_total > 0 and existing_billed + new_total > brr_total + 100:
            db.session.rollback()
            remaining = (brr_total + 100) - existing_billed
            return res(
                f"Billing exceeds BRR amount. BRR total: {brr_total:.2f}, "
                f"already billed: {existing_billed:.2f}",  #, remaining: {remaining:.2f}, allowed buffer: 100.00",
                [], 400
            )

        brb.basic_amount = total_basic
        brb.gst_amount   = total_gst
        brb.total_amount = new_total

        db.session.commit()

        return res(
            "Billing created",
            {
                "brbId":       brb.id,
                "brbNo":       brb.brb_no,
                "brrId":       brr.id,
                "brrNo":       brr.brr_no,
                "projectCode": brr.project_code,
                "billingType": billing_type,
                "ccSummary":   _cc_summary(brb.id, billing_type),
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
# 3. LIST
# ══════════════════════════════════════════════════════════════════

def get_brb_list(data):
    try:
        if not data.get("projectCode"):
            return res("projectCode required", [], 400)

        query = BrbMaster.query.filter(
            BrbMaster.project_code == data.get("projectCode")
        )

        if data.get("billingType"):
            query = query.filter(BrbMaster.billing_type == data.get("billingType"))
        if data.get("vendorId"):
            query = query.filter(BrbMaster.vendor_id == data.get("vendorId"))
        if data.get("brrId"):
            query = query.filter(BrbMaster.brr_id == data.get("brrId"))
        if data.get("orderId"):
            query = query.filter(BrbMaster.order_id == data.get("orderId"))
        if data.get("workflowStatus"):
            query = query.filter(BrbMaster.workflow_status == data.get("workflowStatus"))
        if data.get("search"):
            query = query.filter(BrbMaster.brb_no.ilike(f"%{data.get('search')}%"))

        rows = paginate_query(query.order_by(BrbMaster.id.desc()))[0]

        result = []
        for row in rows:
            order, vendor = _get_order_and_vendor(row.brr, row.billing_type) if row.brr else (None, None)

            result.append({
                "id":             row.id,
                "brbNo":          row.brb_no,
                "brbDate":        _fmt_date(row.brb_date),
                "billingType":    row.billing_type,
                "projectCode":    row.project_code,
                "brrNo":          row.brr.brr_no      if row.brr else None,
                "orderNo":        order.order_no       if order   else None,
                "partyName":      vendor.ledger_name   if vendor  else None,
                "itemCategory":   _resolve_item_category(row.billing_type, order),
                "costHead":       row.cost_head,
                "partyBillNo":    row.party_bill_no,
                "basicAmount":    float(row.basic_amount or 0),
                "totalAmount":    float(row.total_amount or 0),
                "workflowStatus": row.workflow_status,
            })

        return res("Billing list fetched", result, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 4. DETAILS
# ══════════════════════════════════════════════════════════════════

def get_brb_details(brb_id):
    try:
        brb = BrbMaster.query.get(brb_id)
        brr = BrrMaster.query.get(brb.brr_id)
        if not brb:
            return res("Billing not found", [], 404)

        order, vendor = _get_order_and_vendor(brb.brr, brb.billing_type) if brb.brr else (None, None)

        items = []
        for bi in brb.items:
            if brb.billing_type == "GRN":
                gi  = bi.grn_item
                oi  = gi.order_item if gi else None
                grn = bi.grn

                already   = _already_billed_grn(bi.grn_item_id)
                recv_qty  = Decimal(str(gi.current_received_qty or 0)) if gi else Decimal('0')
                avail_qty = max(recv_qty - already, 0)

                items.append({
                    "id":            bi.id,
                    "grnItemId":     bi.grn_item_id,
                    "grnId":         bi.grn_id,
                    "grnNo":         grn.grn_no              if grn else None,
                    "grnDate":       _fmt_date(grn.grn_date) if grn else None,
                    "grnl":          gi.grnl                 if gi  else None,
                    "itemCode":      oi.item_code            if oi  else None,
                    "itemName":      oi.item.item_name       if oi and oi.item else None,
                    "itemUnit":      (oi.item.unit.unit_name if oi and oi.item and oi.item.unit else None),
                    "note":          oi.custom_note if oi else None,
                    "receivedQty":   float(recv_qty),
                    "alreadyBilled": float(already),
                    "availableQty":  float(avail_qty),
                    "billingQty":    float(bi.billing_qty or 0),
                    "rate":          float(bi.rate        or 0),
                    "amount":        float(bi.amount      or 0),
                    "gstPercent":    float(bi.gst_percent or 0),
                    "gstAmount":     float(bi.gst_amount  or 0),
                })
            else:
                si  = bi.srn_item
                oi  = si.pw_order_item if si else None
                srn = bi.srn

                already   = _already_billed_srn(bi.srn_item_id)
                recv_qty  = Decimal(str(si.current_received_qty or 0)) if si else Decimal('0')
                avail_qty = max(recv_qty - already, 0)

                items.append({
                    "id":            bi.id,
                    "srnItemId":     bi.srn_item_id,
                    "srnId":         bi.srn_id,
                    "srnNo":         srn.srn_no              if srn else None,
                    "srnDate":       _fmt_date(srn.srn_date) if srn else None,
                    "srnl":          si.srnl                 if si  else None,
                    "itemCode":      oi.item_code            if oi  else None,
                    "itemName":      oi.item.item_name       if oi and oi.item else None,
                    "itemUnit":      (oi.item.unit.unit_name if oi and oi.item and oi.item.unit else None),
                    "note":          oi.custom_note if oi else None,
                    "receivedQty":   float(recv_qty),
                    "alreadyBilled": float(already),
                    "availableQty":  float(avail_qty),
                    "billingQty":    float(bi.billing_qty or 0),
                    "rate":          float(bi.rate        or 0),
                    "amount":        float(bi.amount      or 0),
                    "gstPercent":    float(bi.gst_percent or 0),
                    "gstAmount":     float(bi.gst_amount  or 0),
                })

        try:
            order_sub_codes = json.loads(order.sub_codes) if order and hasattr(order, "sub_codes") and order.sub_codes else []
        except Exception:
            order_sub_codes = []

        # lazily generate uuid for records created before this column existed
        if not brb.brb_uuid:
            brb.brb_uuid = str(_uuid_lib.uuid4())
            db.session.commit()

        data = {
            # BRB
            "id":             brb.id,
            "uuid":           brb.brb_uuid,
            "brbNo":          brb.brb_no,
            "brbDate":        _fmt_date(brb.brb_date),
            "billingType":    brb.billing_type,
            "itemCategory":   _resolve_item_category(brb.billing_type, order),
            "costHead":       brb.cost_head,
            "partyBillNo":    brb.party_bill_no,
            "partyDate":      _fmt_date(brb.party_date),
            "basicAmount":    float(brb.basic_amount or 0),
            "gstAmount":      float(brb.gst_amount   or 0),
            "totalAmount":    float(brb.total_amount  or 0),
            "workflowStatus": brb.workflow_status,
            "currentLevel":   brb.current_level,
            "locked":         brb.locked,

            # BRR
            "brrId":             brr.id                        if brr else None,
            "brrNo":             brr.brr_no                    if brr else None,
            "brrDate":           _fmt_date(brr.brr_date)       if brr else None,
            "brrPartyBillNo":    brr.party_bill_no              if brr else None,
            "brrPartyDate":      _fmt_date(brr.party_date)     if brr else None,
            "brrBasicAmount":    float(brr.basic_amount or 0)  if brr else 0,
            "brrGstAmount":      float(brr.gst_amount   or 0)  if brr else 0,
            "brrTotalAmount":    float(brr.total_amount  or 0) if brr else 0,
            "brrWorkflowStatus": brr.workflow_status            if brr else None,
            "projectCode":       brr.project_code               if brr else None,
            "orderCategory":     brr.order_category             if brr else None,

            # Vendor
            "vendorId":     vendor.id                  if vendor else None,
            "partyName":    vendor.ledger_name         if vendor else None,
            "partyAddress": vendor.registered_address  if vendor else None,
            "partyGstn":    vendor.gstin               if vendor else None,

            # Order header
            "orderId":          order.id                       if order else None,
            "orderNo":          order.order_no                 if order else None,
            "orderDate":        _fmt_date(order.order_date)    if order else None,
            "billingAddress":   order.billing_address           if order else None,
            "shippingAddress":  order.shipping_address          if order else None,
            "orderBasicAmount": float(order.basic_amount or 0) if order else 0,
            "orderTotalAmount": float(order.total_amount  or 0) if order else 0,
            "subCategoryCodes": order_sub_codes,

            # Billed items + CC summary
            "items":     items,
            "ccSummary": _cc_summary(brb.id, brb.billing_type),
        }

        return res("Billing details fetched", data, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 5. GET BY UUID — no auth (print page)
# ══════════════════════════════════════════════════════════════════

def get_brb_by_uuid(brb_uuid):
    try:
        brb = BrbMaster.query.filter_by(brb_uuid=brb_uuid).first()
        if not brb:
            return res("Billing not found", [], 404)

        # ── users ─────────────────────────────────────────────────
        _uname = lambda rel: rel.username if rel else None

        # ── vendor + order via brr chain ──────────────────────────
        brr = brb.brr
        order, vendor = _get_order_and_vendor(brr, brb.billing_type) if brr else (None, None)

        vendor_info = None
        if vendor:
            v = vendor
            vendor_info = {
                "ledgerName":        v.ledger_name            if hasattr(v, "ledger_name")        else None,
                "registeredAddress": v.registered_address     if hasattr(v, "registered_address") else None,
                "gstin":             v.gstin                  if hasattr(v, "gstin")              else None,
            }

        order_info = None
        if order:
            order_info = {
                "orderNo":          order.order_no                  if hasattr(order, "order_no")          else None,
                "orderDate":        _fmt_date(order.order_date)     if hasattr(order, "order_date")        else None,
                "billingAddress":   order.billing_address           if hasattr(order, "billing_address")   else None,
                "shippingAddress":  order.shipping_address          if hasattr(order, "shipping_address")  else None,
            }

        # ── items ─────────────────────────────────────────────────
        items = []
        for bi in brb.items:
            if brb.billing_type == "GRN":
                gi  = bi.grn_item
                oi  = gi.order_item if gi else None
                grn = bi.grn
                items.append({
                    "receiptNo":   grn.grn_no              if grn else None,
                    "receiptDate": _fmt_date(grn.grn_date) if grn else None,
                    "itemCode":    oi.item_code            if oi  else None,
                    "itemName":    oi.item.item_name       if oi and oi.item else None,
                    "itemUnit":    (oi.item.unit.unit_name if oi and oi.item and oi.item.unit else None),
                    "billingQty":  float(bi.billing_qty or 0),
                    "rate":        float(bi.rate        or 0),
                    "amount":      float(bi.amount      or 0),
                    "gstPercent":  float(bi.gst_percent or 0),
                    "gstAmount":   float(bi.gst_amount  or 0),
                })
            else:
                si  = bi.srn_item
                oi  = si.pw_order_item if si else None
                srn = bi.srn
                items.append({
                    "receiptNo":   srn.srn_no              if srn else None,
                    "receiptDate": _fmt_date(srn.srn_date) if srn else None,
                    "itemCode":    oi.item_code            if oi  else None,
                    "itemName":    oi.item.item_name       if oi and oi.item else None,
                    "itemUnit":    (oi.item.unit.unit_name if oi and oi.item and oi.item.unit else None),
                    "billingQty":  float(bi.billing_qty or 0),
                    "rate":        float(bi.rate        or 0),
                    "amount":      float(bi.amount      or 0),
                    "gstPercent":  float(bi.gst_percent or 0),
                    "gstAmount":   float(bi.gst_amount  or 0),
                })

        data = {
            "id":              brb.id,
            "uuid":            brb.brb_uuid,
            "brbNo":           brb.brb_no,
            "brbDate":         _fmt_date(brb.brb_date),
            "billingType":     brb.billing_type,
            "projectCode":     brr.project_code   if brr else None,
            "orderCategory":   brr.order_category if brr else None,
            "partyBillNo":     brb.party_bill_no,
            "partyDate":       _fmt_date(brb.party_date),
            "basicAmount":     float(brb.basic_amount or 0),
            "gstAmount":       float(brb.gst_amount   or 0),
            "totalAmount":     float(brb.total_amount  or 0),
            "workflowStatus":  brb.workflow_status,
            # BRR ref
            "brrNo":           brr.brr_no              if brr else None,
            "brrDate":         _fmt_date(brr.brr_date) if brr else None,
            # vendor
            "partyName":         vendor_info["ledgerName"]        if vendor_info else None,
            "partyAddress":      vendor_info["registeredAddress"] if vendor_info else None,
            "partyGstn":         vendor_info["gstin"]             if vendor_info else None,
            # order
            "orderNo":           order_info["orderNo"]          if order_info else None,
            "orderDate":         order_info["orderDate"]        if order_info else None,
            "billingAddress":    order_info["billingAddress"]   if order_info else None,
            "shippingAddress":   order_info["shippingAddress"]  if order_info else None,
            # items
            "items":           items,
            # audit
            "createdBy":       _uname(brb.creator),
            "createdAt":       _fmt_date(brb.created_at),
            "approvedBy":      _uname(brb.approver),
            "finalApprovedAt": _fmt_date(brb.final_approved_at),
        }

        return res("Billing fetched", data, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 6. EDIT
# ══════════════════════════════════════════════════════════════════

def edit_brb(brb_id, data, user_id):
    try:
        brb = BrbMaster.query.get(brb_id)
        if not brb:
            return res("Billing not found", [], 404)

        if brb.locked:
            return res("Billing cannot be edited", [], 400)

        if brb.workflow_status not in ["Draft", "Reback"]:
            return res("Only Draft or Reback billing can be edited", [], 400)

        module = get_module_code(brb.billing_type)
        if not is_creator(brb.project_code, get_approval_module(module), user_id):
            return res("You are not authorised to edit billing", [], 403)

        items = data.get("items", [])
        if isinstance(items, str):
            items = json.loads(items)
        if not items:
            return res("Items required", [], 400)

        for key, attr in [
            ("brbDate",     "brb_date"),
            ("partyBillNo", "party_bill_no"),
            ("partyDate",   "party_date"),
            ("costHead",    "cost_head"),
        ]:
            if data.get(key) is not None:
                setattr(brb, attr, data.get(key) or None)

        raw_cat = data.get("itemCategory")
        if raw_cat is not None:
            if isinstance(raw_cat, str):
                try:
                    cat_list = json.loads(raw_cat)
                except Exception:
                    cat_list = [c.strip() for c in raw_cat.split(",") if c.strip()]
            elif isinstance(raw_cat, list):
                cat_list = raw_cat
            else:
                cat_list = []
            brb.item_category = json.dumps(cat_list)

        BrbItem.query.filter_by(brb_id=brb.id).delete()
        db.session.flush()

        total_basic = 0
        total_gst   = 0

        if brb.billing_type == "GRN":
            seen_ids = set()
            for row in items:
                grn_item_id = row.get("grnItemId")
                billing_qty = Decimal(str(row.get("billingQty") or 0))
                if billing_qty <= 0:
                    db.session.rollback()
                    return res(f"Invalid billingQty for grnItemId {grn_item_id}", [], 400)
                if billing_qty != billing_qty.quantize(_QTY_STEP):
                    db.session.rollback()
                    return res(f"Billing qty for GRN item {grn_item_id} allows at most 4 decimals", [], 400)
                if str(grn_item_id) in seen_ids:
                    db.session.rollback()
                    return res(f"GRN item {grn_item_id} is added more than once", [], 400)
                seen_ids.add(str(grn_item_id))

                gi = _locked_grn_item(grn_item_id)
                if not gi:
                    db.session.rollback()
                    return res(f"GRN item {grn_item_id} not found", [], 404)

                already   = _already_billed_grn(grn_item_id)
                available = Decimal(str(gi.current_received_qty or 0)) - already
                if billing_qty > available:
                    db.session.rollback()
                    return res(
                        f"Billing qty {_qty_str(billing_qty)} exceeds remaining qty "
                        f"{_qty_str(max(available, 0))} for GRN item {grn_item_id}",
                        [], 400,
                    )

                oi          = gi.order_item
                rate        = Decimal(str(oi.rate        or 0)) if oi else Decimal('0')
                gst_percent = Decimal(str(oi.gst_percent or 0)) if oi else Decimal('0')
                amount      = billing_qty * rate
                gst_amount  = (amount * gst_percent) / 100

                db.session.add(BrbItem(
                    brb_id=brb.id, grn_id=gi.grn_id, grn_item_id=grn_item_id,
                    billing_qty=billing_qty, rate=rate, amount=amount,
                    gst_percent=gst_percent, gst_amount=gst_amount,
                ))
                total_basic += amount
                total_gst   += gst_amount

        else:
            seen_ids = set()
            for row in items:
                srn_item_id = row.get("srnItemId")
                billing_qty = Decimal(str(row.get("billingQty") or 0))
                if billing_qty <= 0:
                    db.session.rollback()
                    return res(f"Invalid billingQty for srnItemId {srn_item_id}", [], 400)
                if billing_qty != billing_qty.quantize(_QTY_STEP):
                    db.session.rollback()
                    return res(f"Billing qty for SRN item {srn_item_id} allows at most 4 decimals", [], 400)
                if str(srn_item_id) in seen_ids:
                    db.session.rollback()
                    return res(f"SRN item {srn_item_id} is added more than once", [], 400)
                seen_ids.add(str(srn_item_id))

                si = _locked_srn_item(srn_item_id)
                if not si:
                    db.session.rollback()
                    return res(f"SRN item {srn_item_id} not found", [], 404)

                already   = _already_billed_srn(srn_item_id)
                available = Decimal(str(si.current_received_qty or 0)) - already
                if billing_qty > available:
                    db.session.rollback()
                    return res(
                        f"Billing qty {_qty_str(billing_qty)} exceeds remaining qty "
                        f"{_qty_str(max(available, 0))} for SRN item {srn_item_id}",
                        [], 400,
                    )

                oi          = si.pw_order_item
                rate        = Decimal(str(oi.rate        or 0)) if oi else Decimal('0')
                gst_percent = Decimal(str(oi.gst_percent or 0)) if oi else Decimal('0')
                amount      = billing_qty * rate
                gst_amount  = (amount * gst_percent) / 100

                db.session.add(BrbItem(
                    brb_id=brb.id, srn_id=si.srn_id, srn_item_id=srn_item_id,
                    billing_qty=billing_qty, rate=rate, amount=amount,
                    gst_percent=gst_percent, gst_amount=gst_amount,
                ))
                total_basic += amount
                total_gst   += gst_amount

        new_total       = total_basic + total_gst
        brr_total       = Decimal(str(brb.brr.total_amount or 0)) if brb.brr else Decimal('0')
        existing_billed = _brr_billed_amount(brb.brr_id, exclude_brb_id=brb.id)

        if brr_total > 0 and existing_billed + new_total > brr_total + 100:
            db.session.rollback()
            remaining = (brr_total + 100) - existing_billed
            return res(
                f"Billing exceeds BRR amount. BRR total: {brr_total:.2f}, "
                f"already billed: {existing_billed:.2f}, remaining: {remaining:.2f}, allowed buffer: 100.00",
                [], 400
            )

        brb.basic_amount = total_basic
        brb.gst_amount   = total_gst
        brb.total_amount = new_total

        if brb.workflow_status == "Reback":
            brb.correction_sent_at = None

        brb.updated_by = user_id
        brb.updated_at = datetime.utcnow()

        db.session.commit()

        return res(
            "Billing updated",
            {"brbId": brb.id, "brbNo": brb.brb_no, "ccSummary": _cc_summary(brb.id, brb.billing_type)},
            200
        )

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# WORKFLOW HELPERS
# ══════════════════════════════════════════════════════════════════

def _module(data_or_brb):
    """Resolve module code from data dict (create) or BrbMaster object (workflow)."""
    if isinstance(data_or_brb, dict):
        brr = BrrMaster.query.get(data_or_brb.get("brrId"))
        bt  = get_billing_type(brr.order_category) if brr else None
    else:
        bt = data_or_brb.billing_type
    return get_module_code(bt)


# ══════════════════════════════════════════════════════════════════
# 6. SUBMIT
# ══════════════════════════════════════════════════════════════════

def submit_brb(brb_id, submitted_by=None):
    try:
        brb = BrbMaster.query.get(brb_id)
        if not brb:
            return res("Billing not found", [], 404)
        if brb.workflow_status not in ["Draft", "Reback"]:
            return res("Billing already submitted", [], 400)
        if not brb.items:
            return res("Billing has no items", [], 400)

        module = get_module_code(brb.billing_type)

        if brb.workflow_status == "Reback":
            brb.current_level = 0

        first_level = get_first_approver(brb.project_code, get_approval_module(module))

        if not first_level:
            brb.workflow_status   = "Approved"
            brb.locked            = True
            brb.approved_by       = submitted_by
            brb.submitted_at      = datetime.utcnow()
            brb.final_approved_at = datetime.utcnow()
        else:
            brb.workflow_status = f"Pending_L{first_level.level_no}"
            brb.current_level   = first_level.level_no
            brb.locked          = True
            brb.submitted_at    = datetime.utcnow()

        create_history(
            project_code=brb.project_code, module_code=module,
            record_id=brb.id, level_no=brb.current_level,
            action="SUBMIT", action_by=submitted_by
        )

        brb.submitted_by = submitted_by
        brb.updated_by   = submitted_by
        brb.updated_at   = datetime.utcnow()

        db.session.commit()

        try:
            submitter = User.query.get(submitted_by)
            submitter_name = submitter.username if submitter else str(submitted_by)
            if first_level:
                wa.on_submit(
                    module_code="brb",
                    doc_no=brb.brb_no,
                    uuid=str(brb.id),
                    project_code=brb.project_code,
                    submitter_name=submitter_name,
                    approver_user=first_level.user,
                    current_level=first_level.level_no,
                    record_id=brb.id,
                )
        except Exception:
            pass

        return res("Billing submitted", {"brbId": brb.id, "brbNo": brb.brb_no, "workflowStatus": brb.workflow_status}, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 7. APPROVE
# ══════════════════════════════════════════════════════════════════

def approve_brb(brb_id, approved_by=None, comments=None):
    try:
        brb = BrbMaster.query.get(brb_id)
        if not brb:
            return res("Billing not found", [], 404)
        if not brb.workflow_status.startswith("Pending"):
            return res("Billing not pending", [], 400)

        module = get_module_code(brb.billing_type)

        if not is_current_approver(brb.project_code, get_approval_module(module), brb.current_level, approved_by):
            return res("You are not current approver", [], 403)

        gap = get_gap_level(brb.project_code, get_approval_module(module), brb.current_level)
        if gap:
            return res(f"L{gap} is not assigned. Please assign it before approving.", [], 400)

        next_level = get_next_approver(brb.project_code, get_approval_module(module), brb.current_level)

        if next_level:
            create_history(project_code=brb.project_code, module_code=module, record_id=brb.id,
                           level_no=brb.current_level, action="APPROVE", action_by=approved_by, comments=comments)
            brb.current_level   = next_level.level_no
            brb.workflow_status = f"Pending_L{next_level.level_no}"
        else:
            create_history(project_code=brb.project_code, module_code=module, record_id=brb.id,
                           level_no=brb.current_level, action="FINAL_APPROVE", action_by=approved_by, comments=comments)
            brb.workflow_status   = "Approved"
            brb.locked            = True
            brb.approved_by       = approved_by
            brb.final_approved_at = datetime.utcnow()

        brb.updated_by = approved_by
        brb.updated_at = datetime.utcnow()
        db.session.commit()

        try:
            approver_user = User.query.get(approved_by)
            approver_name = approver_user.username if approver_user else str(approved_by)
            if next_level:
                wa.on_approve(
                    module_code="brb",
                    doc_no=brb.brb_no,
                    uuid=str(brb.id),
                    project_code=brb.project_code,
                    approver_name=approver_name,
                    prev_level=brb.current_level,
                    next_approver_user=next_level.user,
                    next_level=next_level.level_no,
                    record_id=brb.id,
                )
            else:
                creator_user = User.query.get(brb.created_by)
                wa.on_final_approve(
                    module_code="brb",
                    doc_no=brb.brb_no,
                    uuid=str(brb.id),
                    project_code=brb.project_code,
                    approver_name=approver_name,
                    creator_user=creator_user,
                    record_id=brb.id,
                )
        except Exception:
            pass

        return res("Billing approved", {"brbId": brb.id, "workflowStatus": brb.workflow_status, "currentLevel": brb.current_level}, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 8. REBACK
# ══════════════════════════════════════════════════════════════════

def reback_brb(brb_id, reback_by=None, comments=None):
    try:
        brb = BrbMaster.query.get(brb_id)
        if not brb:
            return res("Billing not found", [], 404)
        if not brb.workflow_status.startswith("Pending"):
            return res("Billing not pending", [], 400)
        if not comments:
            return res("Comments required", [], 400)

        module = get_module_code(brb.billing_type)

        if not is_current_approver(brb.project_code, get_approval_module(module), brb.current_level, reback_by):
            return res("You are not current approver", [], 403)

        brb.workflow_status    = "Reback"
        brb.locked             = False
        brb.correction_sent_at = datetime.utcnow()
        brb.updated_by         = reback_by
        brb.updated_at         = datetime.utcnow()

        create_history(project_code=brb.project_code, module_code=module, record_id=brb.id,
                       level_no=brb.current_level, action="REBACK", action_by=reback_by, comments=comments)

        db.session.commit()

        try:
            reback_user = User.query.get(reback_by)
            reback_name = reback_user.username if reback_user else str(reback_by)
            creator_user = User.query.get(brb.created_by)
            wa.on_reback(
                module_code="brb",
                doc_no=brb.brb_no,
                uuid=str(brb.id),
                project_code=brb.project_code,
                approver_name=reback_name,
                creator_user=creator_user,
                comments=comments,
                record_id=brb.id,
            )
        except Exception:
            pass

        return res("Billing sent for correction", {"brbId": brb.id, "workflowStatus": brb.workflow_status}, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 9. REJECT
# ══════════════════════════════════════════════════════════════════

def reject_brb(brb_id, rejected_by=None, comments=None):
    try:
        brb = BrbMaster.query.get(brb_id)
        if not brb:
            return res("Billing not found", [], 404)
        if not brb.workflow_status.startswith("Pending"):
            return res("Billing not pending", [], 400)
        if not comments:
            return res("Comments required", [], 400)

        module = get_module_code(brb.billing_type)

        if not is_current_approver(brb.project_code, get_approval_module(module), brb.current_level, rejected_by):
            return res("You are not current approver", [], 403)

        brb.workflow_status = "Rejected"
        brb.locked          = True
        brb.rejected_at     = datetime.utcnow()
        brb.rejected_by     = rejected_by
        brb.status          = "Inactive"
        brb.updated_by      = rejected_by
        brb.updated_at      = datetime.utcnow()

        create_history(project_code=brb.project_code, module_code=module, record_id=brb.id,
                       level_no=brb.current_level, action="REJECT", action_by=rejected_by, comments=comments)

        db.session.commit()

        try:
            rejected_user = User.query.get(rejected_by)
            rejected_name = rejected_user.username if rejected_user else str(rejected_by)
            creator_user = User.query.get(brb.created_by)
            wa.on_reject(
                module_code="brb",
                doc_no=brb.brb_no,
                uuid=str(brb.id),
                project_code=brb.project_code,
                approver_name=rejected_name,
                creator_user=creator_user,
                comments=comments,
                record_id=brb.id,
            )
        except Exception:
            pass

        return res("Billing rejected", {"brbId": brb.id, "workflowStatus": brb.workflow_status}, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 10. HISTORY
# ══════════════════════════════════════════════════════════════════

def get_brb_history(brb_id):
    try:
        brb = BrbMaster.query.get(brb_id)
        if not brb:
            return res("Billing not found", [], 404)

        module = get_module_code(brb.billing_type)
        rows   = get_history(module, brb.id)

        data = [
            {
                "id":        r.id,
                "action":    r.action,
                "level":     r.level_no,
                "comments":  r.comments,
                "actionBy":  r.user.username if r.user else None,
                "createdAt": r.created_at.strftime("%Y-%m-%d %H:%M:%S") if r.created_at else None,
            }
            for r in rows
        ]

        steps = get_approval_steps(
            brb.project_code,
            module,
            brb,
            rows
        )

        return res("History fetched", {
            "workflowStatus": brb.workflow_status,
            "currentLevel":   brb.current_level,
            "approvalSteps":  steps,
            "history":        data,
        }, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


def get_brb_my_approval_status(brb_id, user_id):
    try:
        brb = BrbMaster.query.get(brb_id)
        if not brb:
            return res("BRB not found", [], 404)
        module = get_module_code(brb.billing_type)
        data = get_my_approval_status(brb.project_code, module, brb, user_id)
        return res("Approval status", data, 200)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


def delete_brb(brb_id):
    try:
        brb = BrbMaster.query.get(brb_id)
        if not brb:
            return res("BRB not found", [], 404)
        if brb.locked:
            return res("Only draft BRB can be deleted", [], 400)
        BrbItem.query.filter_by(brb_id=brb.id).delete()
        db.session.delete(brb)
        db.session.commit()
        from app.modules.delete_manager.service import auto_complete_check
        auto_complete_check("BRB", brb_id)
        return res("BRB deleted successfully", [], 200)
    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)

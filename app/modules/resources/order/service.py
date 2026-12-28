from app.utils.date_utils import created_ts
import uuid as _uuid
from collections import defaultdict
from decimal import Decimal
from sqlalchemy import func, case, text
from sqlalchemy.exc import SQLAlchemyError
from app.extensions import db
from app.utils.pagination import paginate_query
import time
from datetime import datetime,date
from app.models.orderMaster import OrderMaster
from app.models.orderMaster  import OrderItem
from app.models.orderMaster  import OrderTermsCondition
from app.models.indent_item import IndentItem
from app.models.indent_master import IndentMaster
from app.models.indent_item import IndentItem
from app.models.item import Item
from app.models.asset import Asset
from app.models.cc_code import CCCode
from app.response import res
from app.cloudinary_uploader import *
from app.modules.work_flow import *
from app.models.term_conditions import *
from app.models.term import Term
from app.models.unit import Unit
from app.models.category_group import *
import json

from app.models.vendor import *
from app.models.project import Project
from app.models.companies import Company
from app.models.user import User
from app.modules.communication import whatsapp_events as wa
from app.utils.date_utils import parse_date

CUSTOMER_SUPPLY_CATEGORY = "Customer_Supply_Order"
SITE_TRANSFER_CATEGORY   = "Site_Transfer_Order"


def _apply_party_logic(order, data):
    category = data.get("categoryCode") or order.category_code

    if category == CUSTOMER_SUPPLY_CATEGORY:
        order.vendor_id             = None
        order.transfer_project_site = None

    elif category == SITE_TRANSFER_CATEGORY:
        order.vendor_id             = None
        order.transfer_project_site = data.get("transferProjectSite")

    else:
        order.vendor_id             = data.get("vendorId")
        order.transfer_project_site = None


def _resolve_party_name(order):
    if order.category_code == CUSTOMER_SUPPLY_CATEGORY:
        return order.project.client_name if order.project else None
    if order.category_code == SITE_TRANSFER_CATEGORY:
        return order.transfer_site_project.client_name if order.transfer_site_project else None
    return order.vendor.ledger_name if order.vendor else None


def get_cc_code_summary(order_id):
    from app.models.asset import Asset as AssetModel

    # normal items
    normal_rows = (
        db.session.query(
            CCCode.cc_code,
            CCCode.cc_name,
            func.sum(OrderItem.amount).label("basic_amount"),
            func.sum(OrderItem.gst_amount).label("gst_amount")
        )
        .join(Item, Item.item_code == OrderItem.item_code)
        .join(CCCode, CCCode.id == Item.cc_code_id)
        .filter(OrderItem.order_id == order_id, OrderItem.is_asset == False)
        .group_by(CCCode.cc_code, CCCode.cc_name)
        .all()
    )

    # asset items
    asset_rows = (
        db.session.query(
            CCCode.cc_code,
            CCCode.cc_name,
            func.sum(OrderItem.amount).label("basic_amount"),
            func.sum(OrderItem.gst_amount).label("gst_amount")
        )
        .join(AssetModel, AssetModel.asset_code == OrderItem.asset_code)
        .join(CCCode, CCCode.id == AssetModel.cc_code_id)
        .filter(OrderItem.order_id == order_id, OrderItem.is_asset == True)
        .group_by(CCCode.cc_code, CCCode.cc_name)
        .all()
    )

    # merge both
    from collections import defaultdict
    summary = defaultdict(lambda: {"ccCode": None, "ccName": None, "basicAmount": 0.0, "gstAmount": 0.0})
    for row in list(normal_rows) + list(asset_rows):
        key = row.cc_code
        summary[key]["ccCode"]       = row.cc_code
        summary[key]["ccName"]       = row.cc_name
        summary[key]["basicAmount"] += float(row.basic_amount or 0)
        summary[key]["gstAmount"]   += float(row.gst_amount or 0)

    rows = list(summary.values())

    return [
        {
            "ccCode":      r["ccCode"],
            "ccName":      r["ccName"],
            "basicAmount": r["basicAmount"],
            "gstAmount":   r["gstAmount"],
            "totalAmount": round(r["basicAmount"] + r["gstAmount"], 2)
        }
        for r in rows
    ]


def generate_order_no():
    db.session.execute(text("SELECT pg_advisory_xact_lock(440000)"))
    last = (
        db.session.query(OrderMaster.order_no)
        .order_by(OrderMaster.id.desc())
        .first()
    )
    if not last:
        return "44001"
    suffix = last[0][2:]  # strip "44"
    if all(c == '9' for c in suffix):
        return "44" + "0" * len(suffix) + "1"
    return "44" + str(int(suffix) + 1).zfill(len(suffix))








def create_order(
        data,
        user_id,
files=None,
):
    start = time.time()
    allowed = is_creator(

        data.get(
            "projectCode"
        ),

        "order",

        user_id
    )

    if not allowed:
        return res(

            "You are not order creator",

            [],

            403
        )

    try:

        items = data.get(
            "items",
            []
        )

        terms = data.get(
            "terms",
            []
        )

        if isinstance(items, str):
            items = json.loads(items)

        if isinstance(terms, str):
            terms = json.loads(terms)


        if not items:

            return res(
                "No items selected",
                [],
                400
            )

        supporting_file = None

        order_file = files.get(
            "orderFile"
        )

        if not order_file:
            return res(

                "Order file required",

                [],

                400
            )

        new_uuid = str(_uuid.uuid4())
        print("Before upload:", time.time() - start)
        supporting_file = (

            upload_file_to_bunny(

                file=
                order_file,

                mainFolder=
                "order",

                subFolder= new_uuid,

                fileName=
                "support"

            )

        )
        xtemp = generate_order_no()
        # if not supporting_file:
        #     return res("ladle miaooo", [], 400)

        order=OrderMaster(

            order_no=xtemp,
            order_uuid=new_uuid,

            project_code=data.get(
                "projectCode"
            ),

            category_code=data.get(
                "categoryCode"
            ),
            sub_code=data.get("subCategoryCode"),

            cost_head=data.get("costHead"),

            order_date=data.get(
                "orderDate"
            ),

            validity_date=data.get(
                "validityDate"
            ),
            quotation_no=data.get("quotationNo"),
            quotation_date=data.get("quotationDate"),

            billing_address=data.get(
                "billingAddress"
            ),
            contact_person =data.get("contactPerson"),
            contact_number=data.get("contactNumber"),
            shipping_address=data.get(
                "shippingAddress"
            ),

            order_message=data.get(
                "orderMessage"
            ),
            supporting_file=
            supporting_file,

            workflow_status=
            "Draft",

            current_level=
            0,

            locked=
            False,

            created_by=user_id


        )

        db.session.add(
            order
        )

        db.session.flush()

        _apply_party_logic(order, data)

        total_basic=0
        total_gst=0


        for row in items:

            indent_item_id=row.get(
                "indentItemId"
            )

            requested_qty=Decimal(str(
                row.get(
                    "qty"
                ) or 0
            ))

            if indent_item_id:
                # ── indent-linked item ────────────────────────
                indent_item=IndentItem.query.get(
                    indent_item_id
                )

                if not indent_item:
                    db.session.rollback()
                    return res(
                        f"Indent item {indent_item_id} not found",
                        [],
                        404
                    )

                previous_qty=(
                    db.session.query(
                        func.coalesce(func.sum(OrderItem.qty), 0)
                    )
                    .join(OrderMaster, OrderMaster.id == OrderItem.order_id)
                    .filter(
                        OrderItem.indent_item_id == indent_item_id,
                        OrderMaster.workflow_status.notin_(("Rejected", "Cancelled"))
                    )
                    .scalar()
                )

                remaining_qty=Decimal(str(indent_item.qty or 0))-Decimal(str(previous_qty or 0))

                ref_code = indent_item.asset_code if indent_item.is_asset else indent_item.item_code

                if requested_qty<=0:
                    db.session.rollback()
                    return res(
                        f"Invalid qty for item {ref_code}",
                        [],
                        400
                    )

                if requested_qty>remaining_qty:
                    db.session.rollback()
                    return res(
                        f"Available qty only {remaining_qty} for item {ref_code}",
                        [],
                        400
                    )

                is_asset      = indent_item.is_asset
                item_code     = indent_item.item_code
                asset_code    = indent_item.asset_code
                note          = row.get("note") or indent_item.note
                location      = indent_item.location
                balance_qty   = round(float(remaining_qty or 0) - float(requested_qty or 0), 3)

            else:
                # ── direct item (no indent) ───────────────────
                is_asset   = bool(row.get("isAsset", False))
                item_code  = None
                asset_code = None

                if is_asset:
                    asset_code = row.get("itemCode")
                    if not asset_code:
                        db.session.rollback()
                        return res("itemCode (asset_code) required", [], 400)
                    if not Asset.query.filter_by(asset_code=asset_code).first():
                        db.session.rollback()
                        return res(f"Asset {asset_code} not found", [], 404)
                else:
                    item_code = row.get("itemCode")
                    if not item_code:
                        db.session.rollback()
                        return res("itemCode required when no indentItemId", [], 400)
                    if not Item.query.filter_by(item_code=item_code).first():
                        db.session.rollback()
                        return res(f"Item {item_code} not found", [], 404)

                if requested_qty<=0:
                    db.session.rollback()
                    return res(f"Invalid qty for item {item_code or asset_code}", [], 400)

                note=row.get("note")
                location=row.get("location")
                balance_qty=0

            rate=Decimal(str(row.get("rate") or 0))
            gst_percent=Decimal(str(row.get("gstPercent") or 0))
            amount=requested_qty*rate
            gst_amount=(amount*gst_percent)/100

            order_item=OrderItem(
                order_id=order.id,
                indent_item_id=indent_item_id or None,
                is_asset=is_asset,
                item_code=item_code,
                asset_code=asset_code,
                custom_note=note,
                qty=requested_qty,
                balance_qty=balance_qty,
                location=location,
                rate=rate,
                amount=amount,
                gst_percent=gst_percent,
                gst_amount=gst_amount
            )

            db.session.add(
                order_item
            )


            total_basic+=amount
            total_gst+=gst_amount

        for idx, row in enumerate(terms, start=1):

            custom_groups = row.get("termGroups")
            db.session.add(
                OrderTermsCondition(
                    order_id=order.id,
                    source_term_id=row.get("sourceTermId"),
                    custom_groups=json.dumps(custom_groups) if custom_groups else None,
                    sequence_no=row.get("sequenceNo", idx),
                    created_by=user_id
                )
            )


        order.basic_amount=total_basic

        order.gst_amount=total_gst

        order.total_amount=(
            total_basic+
            total_gst
        )


        db.session.commit()


        cc_summary = get_cc_code_summary(
            order.id
        )

        return res(
            "Order created",
            {
                "orderId":   order.id,
                "orderNo":   order.order_no,
                "uuid":      order.order_uuid,
                "ccSummary": cc_summary
            },
            201
        )


    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:

        db.session.rollback()

        return res(
            str(e),
            [],
            500
        )

def get_indent_pending_qty_list(
        project_code,
        sub_code,
        asset_only=False):

    try:

        result=[]

        from flask import current_app
        from app.models.asset import Asset as AssetModel

        # Toggle (config PO_SHOW_ASSET_INDENT_ITEMS): when on, a non-asset PO also lists
        # the fixed-asset indent lines. Asset-only POs still list asset lines only.
        show_assets_too = bool(current_app.config.get("PO_SHOW_ASSET_INDENT_ITEMS", False))
        include_normal = not asset_only
        include_assets = asset_only or show_assets_too

        # ── normal items ──────────────────────────────────────────
        if include_normal:
            normal_rows = (
                db.session.query(
                    IndentMaster.indent_no,
                    IndentItem.id.label("indent_item_id"),
                    IndentItem.item_code,
                    Item.item_name,
                    Unit.unit_name.label("item_unit"),
                    IndentItem.qty.label("indent_qty"),
                    IndentItem.note,
                    IndentItem.location,
                    func.coalesce(
                        func.sum(
                            case((OrderMaster.workflow_status.notin_(("Rejected", "Cancelled")), OrderItem.qty), else_=0)
                        ), 0
                    ).label("used_qty")
                )
                .join(IndentItem, IndentMaster.id == IndentItem.indent_id)
                .join(Item, Item.item_code == IndentItem.item_code)
                .outerjoin(Unit, Unit.id == Item.unit_id)
                .outerjoin(OrderItem, OrderItem.indent_item_id == IndentItem.id)
                .outerjoin(OrderMaster, OrderMaster.id == OrderItem.order_id)
                .filter(
                    IndentItem.is_asset == False,
                    IndentMaster.project_code == project_code,
                    IndentMaster.category_code == sub_code,
                    IndentMaster.workflow_status == "Approved"
                )
                .group_by(
                    IndentMaster.indent_no, IndentItem.id, IndentItem.item_code,
                    Item.item_name, Unit.unit_name, IndentItem.qty, IndentItem.location
                )
                .all()
            )

            for row in normal_rows:
                used_qty    = round(float(row.used_qty or 0), 3)
                balance_qty = round(float(row.indent_qty or 0) - used_qty, 3)
                if balance_qty <= 0:
                    continue
                result.append({
                    "indentItemId": row.indent_item_id,
                    "indentNo":     row.indent_no,
                    "itemCode":     row.item_code,
                    "note":         row.note,
                    "itemName":     row.item_name,
                    "itemUnit":     row.item_unit,
                    "indentQty":    round(float(row.indent_qty or 0), 3),
                    "usedQty":      round(float(used_qty or 0), 3),
                    "balanceQty":   balance_qty,
                    "orderQty":     balance_qty,
                    "location":     row.location,
                    "isAsset":      False
                })

        # ── asset items ───────────────────────────────────────────
        if include_assets:
            asset_rows = (
                db.session.query(
                    IndentMaster.indent_no,
                    IndentItem.id.label("indent_item_id"),
                    IndentItem.asset_code,
                    AssetModel.asset_name,
                    Unit.unit_name.label("item_unit"),
                    IndentItem.qty.label("indent_qty"),
                    IndentItem.note,
                    IndentItem.location,
                    func.coalesce(
                        func.sum(
                            case((OrderMaster.workflow_status.notin_(("Rejected", "Cancelled")), OrderItem.qty), else_=0)
                        ), 0
                    ).label("used_qty")
                )
                .join(IndentItem, IndentMaster.id == IndentItem.indent_id)
                .join(AssetModel, AssetModel.asset_code == IndentItem.asset_code)
                .outerjoin(Unit, Unit.id == AssetModel.unit_id)
                .outerjoin(OrderItem, OrderItem.indent_item_id == IndentItem.id)
                .outerjoin(OrderMaster, OrderMaster.id == OrderItem.order_id)
                .filter(
                    IndentItem.is_asset == True,
                    IndentMaster.project_code == project_code,
                    IndentMaster.category_code == sub_code,
                    IndentMaster.workflow_status == "Approved"
                )
                .group_by(
                    IndentMaster.indent_no, IndentItem.id, IndentItem.asset_code,
                    AssetModel.asset_name, Unit.unit_name, IndentItem.qty, IndentItem.location
                )
                .all()
            )

            for row in asset_rows:
                used_qty    = round(float(row.used_qty or 0), 3)
                balance_qty = round(float(row.indent_qty or 0) - used_qty, 3)
                if balance_qty <= 0:
                    continue
                result.append({
                    "indentItemId": row.indent_item_id,
                    "indentNo":     row.indent_no,
                    "itemCode":     row.asset_code,
                    "note":         row.note,
                    "itemName":     row.asset_name,
                    "itemUnit":     row.item_unit,
                    "indentQty":    round(float(row.indent_qty or 0), 3),
                    "usedQty":      round(float(used_qty or 0), 3),
                    "balanceQty":   balance_qty,
                    "orderQty":     balance_qty,
                    "location":     row.location,
                    "isAsset":      True
                })


        return res(
            "Indent list fetched",
            result,
            200
        )


    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:

        return res(
            str(e),
            [],
            500
        )

def get_order_details(
        order_id
):

    try:

        order=(
            OrderMaster.query
            .filter_by(
                id=order_id
            )
            .first()
        )

        if not order:

            return res(
                "Order not found",
                [],
                404
            )


        items=[]

        for item in order.items:

            if item.is_asset:
                item_code  = item.asset_code
                item_name  = item.asset.asset_name if item.asset else None
                item_unit  = item.asset.unit.unit_name if item.asset and item.asset.unit else None
            else:
                item_code  = item.item_code
                item_name  = item.item.item_name if item.item else None
                item_unit  = item.item.unit.unit_name if item.item and item.item.unit else None

            items.append({

                "id":
                item.id,

                "indentItemId":
                item.indent_item_id,

                "indentNo":
                item.indent_item.indent.indent_no if item.indent_item else None,

                "itemCode":
                item_code,

                "itemUnit":
                item_unit,

                "itemName":
                item_name,

                "isAsset":
                item.is_asset,

                "note":item.custom_note ,


                "qty":
                float(item.qty),

                "amendQty":
                float(
                    item.amend_qty or 0
                ),

                "rate":
                float(
                    item.rate or 0
                ),

                "amount":
                float(
                    item.amount or 0
                ),

                "gstPercent":
                float(
                    item.gst_percent or 0
                ),

                "gstAmount":
                float(
                    item.gst_amount or 0
                ),

                "location":
                item.location,

                "balanceQty":
                float(
                    item.balance_qty or 0
                )
            })


        terms=[]

        for t in order.terms_conditions:

            try:
                groups = json.loads(t.custom_groups) if t.custom_groups else []
            except Exception:
                groups = []

            term_type = None
            if t.source_term_id:
                master = Term.query.get(t.source_term_id)
                if master:
                    term_type = master.term_type

            terms.append({
                "termId": t.id,
                "sourceTermId": t.source_term_id,
                "sequenceNo": t.sequence_no,
                "termType": term_type,
                "termGroups": groups,
            })
        cc_summary = get_cc_code_summary(
            order.id
        )

        data={

            "id":
            order.id,
            "uuid": order.order_uuid,
            "orderNo":
            order.order_no,

            "projectCode":
            order.project_code,

            "projectName":
            order.project.project_name,

            "orderFile": order.supporting_file ,
            "subCategoryCode":order.sub_code,
            "categoryCode": order.category_code,
            "costHead": order.cost_head,
            "vendorId":order.vendor_id,
            "partyName": _resolve_party_name(order),
            "transferProjectSite": order.transfer_project_site,
            "transferProjectName": order.transfer_site_project.project_name if order.transfer_site_project else None,
            "contactPerson": order.contact_person,
            "contactNumber": order.contact_number,
            "orderDate": str( order.order_date ),

            "validityDate": str( order.validity_date ) if order.validity_date
            else None,

            "billingAddress":order.billing_address,
            "shippingAddress":order.shipping_address,

            "orderMessage":
            order.order_message,
            "bookedAmount":order.booked_amount,
            "quotationNo":order. quotation_no,
            "quotationDate":order.quotation_date.strftime(
                    "%Y-%m-%d") if order.quotation_date else None,
            "basicAmount":
            float(
                order.basic_amount
            ),

            "gstAmount":
            float(
                order.gst_amount
            ),

            "totalAmount":
            float(
                order.total_amount
            ),

            "workflowStatus":
            order.workflow_status,

            "items":
            items,

            "ccSummary":cc_summary,

            "terms":
            terms
        }

        return res(
            "Order details fetched",
            data,
            200
        )

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:

        return res(
            str(e),
            [],
            500
        )

def get_order_list(
        data
):

    try:

        # REQUIRED
        if not data.get(
                "projectCode"
        ):

            return res(

                "projectCode required",

                [],

                400
            )


        query=OrderMaster.query.filter(

            OrderMaster.project_code==

            data.get(
                "projectCode"
            )

        )


        # OPTIONAL
        if data.get(
                "subCategoryCode"
        ):

            query=query.filter(

                OrderMaster.sub_code==

                data.get(
                    "subCategoryCode"
                )
            )


        # OPTIONAL
        if data.get(
                "categoryCode"
        ):

            query=query.filter(

                OrderMaster.category_code==

                data.get(
                    "categoryCode"
                )
            )


        if data.get(
                "workflowStatus"
        ):

            query=query.filter(

                OrderMaster.workflow_status==

                data.get(
                    "workflowStatus"
                )
            )


        if data.get(
                "search"
        ):

            query=query.filter(

                OrderMaster.order_no.ilike(

                    f"%{data.get('search')}%"
                )

            )


        rows=(
            paginate_query(query
            .order_by(
                OrderMaster.id.desc()
            ))[0]
        )


        data=[]


        for row in rows:

            data.append({

                "createdTs": created_ts(getattr(row, "created_at", None)),
                "id":
                row.id,

                "orderNo":
                row.order_no,

                "partyName": _resolve_party_name(row),

                "projectCode":
                row.project_code,

                "projectName":
                row.project.project_name
                if row.project
                else None,

                "orderDate":
                str(
                    row.order_date
                ),

                "categoryCode":
                row.category_code,

                "basicAmount":
                float(
                    row.basic_amount
                    or 0
                ),

                "gstAmount":
                float(
                    row.gst_amount
                    or 0
                ),

                "totalAmount":
                float(
                    row.total_amount
                    or 0
                ),

                "status":
                row.workflow_status,
                "booked":row.booked_amount

            })


        return res(
            "Orders fetched",
            data,
            200
        )


    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:

        return res(
            str(e),
            [],
            500
        )

def submit_order(
        order_id,
        submitted_by=None
):

    try:

        order = OrderMaster.query.get(
            order_id
        )

        if not order:

            return res(
                "Order not found",
                [],
                404
            )

        # ==========================================
        # ONLY DRAFT / REBACK CAN SUBMIT
        # ==========================================

        if order.workflow_status not in [
            "Draft",
            "Reback"
        ]:

            return res(
                "Order already submitted",
                [],
                400
            )

        # ==========================================
        # MUST HAVE ITEMS
        # ==========================================

        if not order.items:

            return res(
                "Order has no items",
                [],
                400
            )

        # ==========================================
        # CHAIN LOCK: LINKED INDENTS MUST BE APPROVED
        # (bulk GRN upload backfills a Draft indent)
        # ==========================================

        pending_indents = sorted({
            oi.indent_item.indent.indent_no
            for oi in order.items
            if oi.indent_item and oi.indent_item.indent
            and oi.indent_item.indent.workflow_status != "Approved"
        })

        if pending_indents:

            return res(
                f"Indent {', '.join(pending_indents)} is not approved — "
                f"approve the indent before submitting this PO",
                [],
                400
            )

        # ==========================================
        # RESTART LEVEL ON REBACK
        # ==========================================

        if order.workflow_status == "Reback":

            order.current_level = 0

        # ==========================================
        # FIND FIRST APPROVER
        # ==========================================

        first_level = get_first_approver(

            order.project_code,

            "order"
        )

        # ==========================================
        # NO APPROVER → AUTO APPROVE
        # ==========================================

        if not first_level:

            order.workflow_status = "Approved"

            order.locked = True

            order.approved_by = submitted_by

            order.submitted_at = datetime.utcnow()

            order.final_approved_at = datetime.utcnow()

        else:

            order.workflow_status = (
                f"Pending_L{first_level.level_no}"
            )

            order.current_level = (
                first_level.level_no
            )

            order.locked = True

            order.submitted_at = datetime.utcnow()

        # ==========================================
        # HISTORY
        # ==========================================

        create_history(

            project_code=order.project_code,

            module_code="order",

            record_id=order.id,

            level_no=order.current_level,

            action="SUBMIT",

            action_by=submitted_by
        )

        order.updated_by = submitted_by
        order.submitted_by = submitted_by
        order.updated_at = datetime.utcnow()

        db.session.commit()

        try:
            submitter = User.query.get(submitted_by)
            submitter_name = submitter.username if submitter else str(submitted_by)
            if first_level:
                wa.on_submit(
                    module_code="order",
                    doc_no=order.order_no,
                    uuid=str(order.order_uuid),
                    project_code=order.project_code,
                    submitter_name=submitter_name,
                    approver_user=first_level.user,
                    current_level=first_level.level_no,
                    record_id=order.id,
                )
        except Exception:
            pass

        return res(

            "Order submitted successfully",

            {
                "orderId": order.id,
                "orderNo": order.order_no,
                "workflowStatus": order.workflow_status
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


def approve_order(
        order_id,
        approved_by=None,
        comments=None
):

    try:

        order = OrderMaster.query.get(
            order_id
        )

        if not order:

            return res(
                "Order not found",
                [],
                404
            )

        # ==========================================
        # ONLY PENDING CAN APPROVE
        # ==========================================

        if not order.workflow_status.startswith(
            "Pending"
        ):

            return res(
                "Order not pending",
                [],
                400
            )

        # ==========================================
        # CHECK CURRENT APPROVER
        # ==========================================

        allowed = is_current_approver(

            order.project_code,

            "order",

            order.current_level,

            approved_by
        )

        if not allowed:

            return res(
                "You are not current approver",
                [],
                403
            )

        gap = get_gap_level(order.project_code, "order", order.current_level)
        if gap:
            return res(f"L{gap} is not assigned. Please assign it before approving.", [], 400)

        prev_level = order.current_level  # capture before mutation

        # ==========================================
        # FIND NEXT LEVEL
        # ==========================================

        next_level = get_next_approver(

            order.project_code,

            "order",

            order.current_level
        )

        if next_level:

            # ======================================
            # INTERMEDIATE → ADVANCE LEVEL
            # ======================================

            create_history(

                project_code=order.project_code,

                module_code="order",

                record_id=order.id,

                level_no=order.current_level,

                action="APPROVE",

                action_by=approved_by,

                comments=comments
            )

            order.current_level = next_level.level_no

            order.workflow_status = (
                f"Pending_L{next_level.level_no}"
            )

        else:

            # ======================================
            # FINAL APPROVAL
            # ======================================

            create_history(

                project_code=order.project_code,

                module_code="order",

                record_id=order.id,

                level_no=order.current_level,

                action="FINAL_APPROVE",

                action_by=approved_by,

                comments=comments
            )

            order.workflow_status = "Approved"

            order.locked = True

            order.approved_by = approved_by

            order.final_approved_at = datetime.utcnow()

        order.updated_by = approved_by

        order.updated_at = datetime.utcnow()

        db.session.commit()

        try:
            approver_user = User.query.get(approved_by)
            approver_name = approver_user.username if approver_user else str(approved_by)
            if next_level:
                wa.on_approve(
                    module_code="order",
                    doc_no=order.order_no,
                    uuid=str(order.order_uuid),
                    project_code=order.project_code,
                    approver_name=approver_name,
                    prev_level=prev_level,
                    next_approver_user=next_level.user,
                    next_level=next_level.level_no,
                    record_id=order.id,
                )
            else:
                creator_user = User.query.get(order.created_by)
                external_phone = order.vendor.whatsapp_number if order.vendor else None
                wa.on_final_approve(
                    module_code="order",
                    doc_no=order.order_no,
                    uuid=str(order.order_uuid),
                    project_code=order.project_code,
                    approver_name=approver_name,
                    creator_user=creator_user,
                    record_id=order.id,
                    external_phone=external_phone,
                )
        except Exception:
            pass

        return res(

            "Order approved successfully",

            {
                "orderId": order.id,
                "workflowStatus": order.workflow_status,
                "currentLevel": order.current_level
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


def reback_order(
        order_id,
        reback_by=None,
        comments=None
):

    try:

        order = OrderMaster.query.get(
            order_id
        )

        if not order:

            return res(
                "Order not found",
                [],
                404
            )

        # ==========================================
        # ONLY PENDING CAN REBACK
        # ==========================================

        if not order.workflow_status.startswith(
            "Pending"
        ):

            return res(
                "Order not pending",
                [],
                400
            )

        # ==========================================
        # COMMENT REQUIRED
        # ==========================================

        if not comments:

            return res(
                "Comments required",
                [],
                400
            )

        # ==========================================
        # CURRENT APPROVER CHECK
        # ==========================================

        allowed = is_current_approver(

            order.project_code,

            "order",

            order.current_level,

            reback_by
        )

        if not allowed:

            return res(
                "You are not current approver",
                [],
                403
            )

        order.workflow_status = "Reback"

        order.locked = False

        order.correction_sent_at = datetime.utcnow()

        order.updated_by = reback_by

        order.updated_at = datetime.utcnow()

        create_history(

            project_code=order.project_code,

            module_code="order",

            record_id=order.id,

            level_no=order.current_level,

            action="REBACK",

            action_by=reback_by,

            comments=comments
        )

        db.session.commit()

        try:
            reback_user = User.query.get(reback_by)
            reback_name = reback_user.username if reback_user else str(reback_by)
            creator_user = User.query.get(order.created_by)
            wa.on_reback(
                module_code="order",
                doc_no=order.order_no,
                uuid=str(order.order_uuid),
                project_code=order.project_code,
                approver_name=reback_name,
                creator_user=creator_user,
                comments=comments,
                record_id=order.id,
            )
        except Exception:
            pass

        return res(

            "Order sent for correction",

            {
                "orderId": order.id,
                "workflowStatus": order.workflow_status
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


def reject_order(
        order_id,
        rejected_by=None,
        comments=None
):

    try:

        order = OrderMaster.query.get(
            order_id
        )

        if not order:

            return res(
                "Order not found",
                [],
                404
            )

        # ==========================================
        # ONLY PENDING CAN REJECT
        # ==========================================

        if not order.workflow_status.startswith(
            "Pending"
        ):

            return res(
                "Order not pending",
                [],
                400
            )

        # ==========================================
        # COMMENT REQUIRED
        # ==========================================

        if not comments:

            return res(
                "Comments required",
                [],
                400
            )

        # ==========================================
        # CURRENT APPROVER CHECK
        # ==========================================

        allowed = is_current_approver(

            order.project_code,

            "order",

            order.current_level,

            rejected_by
        )

        if not allowed:

            return res(
                "You are not current approver",
                [],
                403
            )

        order.workflow_status = "Rejected"

        order.locked = True

        order.rejected_at = datetime.utcnow()

        order.rejected_by = rejected_by

        order.status = "Inactive"

        order.updated_by = rejected_by

        order.updated_at = datetime.utcnow()

        create_history(

            project_code=order.project_code,

            module_code="order",

            record_id=order.id,

            level_no=order.current_level,

            action="REJECT",

            action_by=rejected_by,

            comments=comments
        )

        db.session.commit()

        try:
            rejected_user = User.query.get(rejected_by)
            rejected_name = rejected_user.username if rejected_user else str(rejected_by)
            creator_user = User.query.get(order.created_by)
            wa.on_reject(
                module_code="order",
                doc_no=order.order_no,
                uuid=str(order.order_uuid),
                project_code=order.project_code,
                approver_name=rejected_name,
                creator_user=creator_user,
                comments=comments,
                record_id=order.id,
            )
        except Exception:
            pass

        return res(

            "Order rejected successfully",

            {
                "orderId": order.id,
                "workflowStatus": order.workflow_status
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

def delete_order(
        order_id
):

    try:

        order=OrderMaster.query.get(
            order_id
        )

        if not order:

            return res(
                "Order not found",
                [],
                404
            )


        # =============================
        # ALLOW ONLY EDITABLE
        # =============================

        if order.locked:

            return res(

                "Only Draft/Reback order can delete",

                [],

                400
            )


        # =============================
        # DELETE ITEMS
        # =============================

        OrderItem.query.filter_by(

            order_id=order.id

        ).delete()


        # =============================
        # DELETE TERMS
        # =============================

        if hasattr(
                order,
                "terms_conditions"
        ):

            for row in order.terms_conditions:

                db.session.delete(
                    row
                )


        # =============================
        # DELETE MASTER
        # =============================

        db.session.delete(
            order
        )

        db.session.commit()

        from app.modules.delete_manager.service import auto_complete_check
        auto_complete_check("ORDER", order_id)

        return res(

            "Order deleted successfully",

            [],

            200
        )

    except SQLAlchemyError as e:

        db.session.rollback()

        return res(
            str(e),
            [],
            500
        )

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:

        db.session.rollback()

        return res(
            str(e),
            [],
            500
        )


def get_order_history(
        order_id
):

    try:

        order=OrderMaster.query.get(
            order_id
        )

        if not order:

            return res(
                "Order not found",
                [],
                404
            )

        rows=get_history(

            "order",

            order.id
        )

        data=[]

        for row in rows:

            data.append({

                "id":
                row.id,

                "action":
                row.action,

                "level":
                row.level_no,

                "comments":
                row.comments,

                "actionBy":
                (
                    row.user.username
                    if row.user
                    else None
                ),

                "createdAt":
                row.created_at.strftime(
                    "%Y-%m-%d %H:%M:%S"
                )
                if row.created_at
                else None
            })

        steps = get_approval_steps(
            order.project_code,
            "order",
            order,
            rows
        )

        return res(

            "Order history fetched",

            {
                "workflowStatus": order.workflow_status,
                "currentLevel":   order.current_level,
                "approvalSteps":  steps,
                "history":        data,
            },

            200
        )

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:

        return res(
            str(e),
            [],
            500
        )



# =========================================================
# GET FULL ORDER DETAILS BY UUID
# =========================================================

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


def get_order_by_uuid(order_uuid):
    try:
        order = OrderMaster.query.filter_by(order_uuid=order_uuid).first()
        if not order:
            return res("Order not found", [], 404)

        # ── Project (FK resolved) ──────────────────────────────────
        project = order.project
        project_info = None
        if project:
            project_info = {
                "projectCode":            project.project_code,
                "projectName":            project.project_name,
                "clientName":             project.client_name,
                "projectDetails":         project.project_details,
                "registeredAddress":      project.registered_address,
                "billingAddress":         project.billing_address,
                "shippingAddress":        project.shipping_address,
                "state":                  project.state,
                "stateCode":              project.state_code,
                "gstn":                   project.gstn,
                "projectManager":         project.project_manager,
                "commercialManager":      project.commercial_manager,
                "projMgmtContact":        project.proj_mgmt_contact_number,
                "projMgmtEmail":          project.proj_mgmt_email_id,
                "commMgmtContact":        project.comm_mgmt_contact_number,
                "commMgmtEmail":          project.comm_mgmt_email_id,
                "initialOrderValue":      project.initial_order_value,
                "revisedOrderValue":      project.revised_order_value,
                "scheduleDate":           str(project.schedule_date) if project.schedule_date else None,
                "scheduleCompletionDate": str(project.schedule_completion_date) if project.schedule_completion_date else None,
                "originalStartDate":      str(project.original_start_date) if project.original_start_date else None,
                "extendedCompleteDate":   str(project.extended_complete_date) if project.extended_complete_date else None,
                "projectStatus":          project.status,
            }

        # ── Sub-category (FK resolved) ─────────────────────────────
        sub_cat = CategoryMaster.query.filter_by(fixed_code=order.sub_code).first()
        sub_category_info = {
            "subCategoryCode": order.sub_code,
            "subCategoryName": sub_cat.category_name if sub_cat else None,
        }

        # ── Vendor (FK resolved) ───────────────────────────────────
        vendor = order.vendor
        vendor_info = None
        if vendor:
            vendor_info = {
                "vendorId":          vendor.id,
                "ledgerCode":        vendor.ledger_code,
                "ledgerName":        vendor.ledger_name,
                "gstin":             vendor.gstin,
                "pan":               vendor.pan,
                "stateName":         vendor.state_name,
                "stateCode":         vendor.state_code,
                "registeredAddress": vendor.registered_address,
                "primaryContact":    vendor.primary_contact_person,
                "primaryPhone":      vendor.primary_contact_number,
                "email": vendor.email
            }

        # ── Transfer project (FK resolved) ─────────────────────────
        transfer_project_info = None
        if order.transfer_site_project:
            tp = order.transfer_site_project
            transfer_project_info = {
                "projectCode": tp.project_code,
                "projectName": tp.project_name,
                "clientName":  tp.client_name,
            }

        # ── Party name (resolved via category logic) ───────────────
        party_name = _resolve_party_name(order)

        # ── People (all user FKs resolved) ────────────────────────
        def _uname(u): return u.username if u else None
        creator_name  = _uname(order.creator)
        approver_name = _uname(order.approver)
        rejector_name = _uname(order.rejector)
        submitter_name = _uname(order.submitter)
        updater_name  = _uname(order.updater)

        # ── Items (full detail per line, with totals) ──────────────
        items_list = []
        for item in order.items:
            itm = item.item
            qty        = float(item.qty or 0)
            rate       = float(item.rate or 0)
            amount     = float(item.amount or 0)
            gst_pct    = float(item.gst_percent or 0)
            gst_amount = float(item.gst_amount or 0)
            items_list.append({
                "lineId":        item.id,
                "itemCode":      item.item_code,
                "itemName":      itm.item_name if itm else None,
                "itemDescription": itm.item_description if itm else None,
                "hsnSac":        itm.hsn_sac if itm else None,
                "unit":          itm.unit.short_name if itm and itm.unit else None,
                "indentItemId":  item.indent_item_id,
                "indentNo":      (
                    item.indent_item.indent.indent_no
                    if item.indent_item and item.indent_item.indent
                    else None
                ),
                "customNote":    item.custom_note,
                "location":      item.location,
                "qty":           qty,
                "amendQty":      float(item.amend_qty or 0),
                "usedQty":       float(item.used_qty or 0),
                "balanceQty":    float(item.balance_qty or 0),
                "rate":          rate,
                "basicAmount":   amount,
                "gstPercent":    gst_pct,
                "gstAmount":     gst_amount,
                "lineTotal":     amount + gst_amount,
                "itemStatus":    item.item_status,
            })

        # ── GST breakup by slab ────────────────────────────────────
        gst_slab_map = defaultdict(lambda: {
            "gstPercent": 0.0,
            "itemCount":  0,
            "basicAmount": 0.0,
            "gstAmount":  0.0,
            "totalAmount": 0.0,
            "hsnList":    []
        })
        for row in items_list:
            key  = str(row["gstPercent"])
            slab = gst_slab_map[key]
            slab["gstPercent"]  = row["gstPercent"]
            slab["itemCount"]  += 1
            slab["basicAmount"] = slab["basicAmount"] + row["basicAmount"]
            slab["gstAmount"]   = slab["gstAmount"]   + row["gstAmount"]
            slab["totalAmount"] = slab["totalAmount"]  + row["lineTotal"]
            hsn = row.get("hsnSac")
            if hsn and hsn not in slab["hsnList"]:
                slab["hsnList"].append(hsn)

        gst_breakup = sorted(gst_slab_map.values(), key=lambda x: x["gstPercent"])

        # ── Terms & conditions (parsed) ────────────────────────────
        terms_list = []
        for t in order.terms_conditions:
            try:
                groups = json.loads(t.custom_groups) if t.custom_groups else []
            except Exception:
                groups = []
            term_type = None
            if t.source_term_id:
                master = Term.query.get(t.source_term_id)
                if master:
                    term_type = master.term_type
            terms_list.append({
                "termId":      t.id,
                "sourceTermId": t.source_term_id,
                "sequenceNo":  t.sequence_no,
                "termType":    term_type,
                "termGroups":  groups,
                "status":      t.status,
            })

        # ── CC-code summary ────────────────────────────────────────
        cc_summary = get_cc_code_summary(order.id)

        # ── History ────────────────────────────────────────────────
        history_list = []
        for h in get_history("order", order.id):
            history_list.append({
                "historyId": h.id,
                "action":    h.action,
                "level":     h.level_no,
                "comments":  h.comments,
                "actionBy":  h.user.username if h.user else None,
                "actionAt":  h.created_at.strftime("%Y-%m-%d %H:%M:%S") if h.created_at else None,
            })

        # ── Financial totals ───────────────────────────────────────
        total_basic  = float(order.basic_amount or 0)
        total_gst    = float(order.gst_amount or 0)
        total_amount = float(order.total_amount or 0)
        booked       = float(order.booked_amount or 0)

        response = {
            # ── Identity ──────────────────────────────────────────
            "id":        order.id,
            "uuid":      order.order_uuid,
            "orderNo":   order.order_no,

            # ── Project (FK resolved) ──────────────────────────────
            "project":   project_info,

            # ── Sub-category (FK resolved) ─────────────────────────
            "subCategory": sub_category_info,

            # ── Category & cost head ───────────────────────────────
            "categoryCode": order.category_code,
            "costHead":     order.cost_head,

            # ── Company ────────────────────────────────────────────
            "company":   _company_info(),

            # ── Vendor (FK resolved) ───────────────────────────────
            "vendor":    vendor_info,
            "partyName": party_name,

            # ── Transfer site (FK resolved, if applicable) ─────────
            "transferSiteProject": transfer_project_info,

            # ── Order header fields ────────────────────────────────
            "orderDate":      str(order.order_date) if order.order_date else None,
            "quotationNo":    order.quotation_no,
            "quotationDate":  order.quotation_date.strftime("%Y-%m-%d") if order.quotation_date else None,
            "validityDate":   str(order.validity_date) if order.validity_date else None,
            "billingAddress": order.billing_address,
            "shippingAddress": order.shipping_address,
            "contactPerson":  order.contact_person,
            "contactNumber":  order.contact_number,
            "orderMessage":   order.order_message,
            "orderFile":      order.supporting_file,

            # ── Status ────────────────────────────────────────────
            "workflowStatus": order.workflow_status,
            "recordStatus":   order.status,
            "currentLevel":   order.current_level,
            "locked":         order.locked,

            # ── People (all FKs resolved) ──────────────────────────
            "createdBy":   creator_name,
            "submittedBy": submitter_name,
            "approvedBy":  approver_name,
            "rejectedBy":  rejector_name,
            "updatedBy":   updater_name,

            # ── Timestamps ────────────────────────────────────────
            "createdAt":        order.created_at.strftime("%Y-%m-%d %H:%M:%S") if order.created_at else None,
            "updatedAt":        order.updated_at.strftime("%Y-%m-%d %H:%M:%S") if order.updated_at else None,
            "submittedAt":      order.submitted_at.strftime("%Y-%m-%d %H:%M:%S") if order.submitted_at else None,
            "finalApprovedAt":  order.final_approved_at.strftime("%Y-%m-%d %H:%M:%S") if order.final_approved_at else None,
            "rejectedAt":       order.rejected_at.strftime("%Y-%m-%d %H:%M:%S") if order.rejected_at else None,
            "correctionSentAt": order.correction_sent_at.strftime("%Y-%m-%d %H:%M:%S") if order.correction_sent_at else None,

            # ── Financials ────────────────────────────────────────
            "financials": {
                "basicAmount":  total_basic,
                "gstAmount":    total_gst,
                "totalAmount":  total_amount,
                "bookedAmount": booked,
            },

            # ── GST breakup by slab ────────────────────────────────
            "gstBreakup": gst_breakup,

            # ── CC-code summary ────────────────────────────────────
            "ccSummary": cc_summary,

            # ── Items (every line, full detail) ───────────────────
            "items": items_list,

            # ── Terms & conditions ─────────────────────────────────
            "termsConditions": terms_list,

            # ── Workflow history ───────────────────────────────────
            "history": history_list,
        }

        return res("Order details fetched successfully", response, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


def edit_order(order_id, data, user_id, files=None):
    try:

        order = OrderMaster.query.get(order_id)

        if not order:
            return res("Order not found", [], 404)

        # ── lock check ────────────────────────────────────────
        if order.locked:
            return res("Order cannot be edited", [], 400)

        # ── creator check (was missing) ───────────────────────
        allowed = is_creator(order.project_code, "order", user_id)
        if not allowed:
            return res("You are not order creator", [], 403)

        # ── basic validation ──────────────────────────────────
        items = data.get("items")
        if not items:
            return res("Items required", [], 400)


        # ── header fields ─────────────────────────────────────
        _apply_party_logic(order, data)
        order.order_date = parse_date(data.get("orderDate", order.order_date), "orderDate")
        order.validity_date = parse_date(data.get("validityDate", order.validity_date), "validityDate")
        order.billing_address = data.get("billingAddress", order.billing_address)
        order.shipping_address = data.get("shippingAddress", order.shipping_address)
        order.order_message = data.get("orderMessage",order.order_message)
        order.quotation_no = data.get("quotationNo", order.quotation_no)
        order.quotation_date=data.get("quotationDate",order.quotation_date)
        order.contact_person=data.get("contactPerson",order.contact_person)
        order.contact_number=data.get("contactNumber",order.contact_number)


        # ── file update ───────────────────────────────────────
        order_file = files.get("orderFile") if files else None
        if order_file:
            if order.supporting_file:
                delete_file_from_storage(order.supporting_file)
            order.supporting_file = upload_file_to_bunny(
                file=order_file,
                mainFolder="order",
                subFolder=order.id,
                fileName=f"support_{int(time.time())}"
            )
        elif data.get("clearOrderFile") == "true":
            delete_file_from_storage(order.supporting_file)
            order.supporting_file = None

        # ── wipe old items & terms ────────────────────────────
        # Delete first so previous_qty query below excludes this order cleanly
        OrderItem.query.filter_by(order_id=order.id).delete()
        OrderTermsCondition.query.filter_by(order_id=order.id).delete()
        db.session.flush()  # flush so subquery sees deletions

        # ── rebuild items ─────────────────────────────────────
        total_basic = 0
        total_gst = 0

        if isinstance(items, str):
            items = json.loads(items)



        for row in items:

            indent_item_id = row.get("indentItemId")
            qty = Decimal(str(row.get("qty") or 0))

            if indent_item_id:
                # ── indent-linked item ────────────────────────
                indent_item = IndentItem.query.get(indent_item_id)
                if not indent_item:
                    db.session.rollback()
                    return res("Indent item not found", [], 404)

                previous_qty = (
                    db.session.query(
                        func.coalesce(func.sum(OrderItem.qty), 0)
                    )
                    .join(OrderMaster, OrderMaster.id == OrderItem.order_id)
                    .filter(
                        OrderItem.indent_item_id == indent_item_id,
                        OrderMaster.workflow_status.notin_(("Rejected", "Cancelled"))
                    )
                    .scalar()
                )

                remaining_qty = Decimal(str(indent_item.qty or 0)) - Decimal(str(previous_qty or 0))

                if qty <= 0:
                    db.session.rollback()
                    return res(f"Invalid qty for {indent_item.item_code}", [], 400)

                if qty > remaining_qty:
                    db.session.rollback()
                    return res(
                        f"Only {remaining_qty} available for {indent_item.item_code}",
                        [], 400
                    )

                item_code = indent_item.item_code
                note = row.get("note") or indent_item.note
                location = indent_item.location
                balance_qty = round(float(remaining_qty or 0) - float(qty or 0), 3)

            else:
                # ── direct item (no indent) ───────────────────
                item_code = row.get("itemCode")
                if not item_code:
                    db.session.rollback()
                    return res("itemCode required when no indentItemId", [], 400)

                item_exists = Item.query.filter_by(item_code=item_code).first()
                if not item_exists:
                    db.session.rollback()
                    return res(f"Item {item_code} not found", [], 404)

                if qty <= 0:
                    db.session.rollback()
                    return res(f"Invalid qty for item {item_code}", [], 400)

                note = row.get("note")
                location = row.get("location")
                balance_qty = 0

            rate = Decimal(str(row.get("rate") or 0))
            gst = Decimal(str(row.get("gstPercent") or 0))
            amount = qty * rate
            gst_amount = (amount * gst) / 100

            db.session.add(OrderItem(
                order_id=order.id,
                indent_item_id=indent_item_id or None,
                item_code=item_code,
                custom_note=note,
                qty=qty,
                balance_qty=balance_qty,
                location=location,
                rate=rate,
                amount=amount,
                gst_percent=gst,
                gst_amount=gst_amount,
            ))

            total_basic += amount
            total_gst += gst_amount

        # ── rebuild terms ─────────────────────────────────────
        terms = data.get("terms", [])

        if isinstance(terms, str):
            terms = json.loads(terms)

        for idx, row in enumerate(terms, start=1):

            custom_groups = row.get("termGroups")
            db.session.add(OrderTermsCondition(
                order_id=order.id,
                source_term_id=row.get("sourceTermId"),
                custom_groups=json.dumps(custom_groups) if custom_groups else None,
                sequence_no=row.get("sequenceNo", idx),
                created_by=user_id,
            ))

        # ── totals ────────────────────────────────────────────
        order.basic_amount = total_basic
        order.gst_amount = total_gst
        order.total_amount = total_basic + total_gst

        # clear reback timestamp when creator resubmits edits
        if order.workflow_status == "Reback":
            order.correction_sent_at = None

        order.updated_by = user_id
        order.updated_at = datetime.utcnow()

        db.session.commit()

        data=[{"orderId": order.id, "orderNo": order.order_no, "orderFile": order.supporting_file}]
        return res(
            "Order updated successfully",
            data,
            200,
        )

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def get_order_my_approval_status(order_id, user_id):
    try:
        order = OrderMaster.query.get(order_id)
        if not order:
            return res("Order not found", [], 404)
        data = get_my_approval_status(order.project_code, "order", order, user_id)
        return res("Approval status", data, 200)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)

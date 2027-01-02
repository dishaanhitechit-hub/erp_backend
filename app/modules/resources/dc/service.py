# app/modules/resources/dc/service.py
# Delivery Challan

from app.utils.date_utils import created_ts
from sqlalchemy import func, or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import selectinload
from app.extensions import db
from app.utils.pagination import paginate_query
from datetime import datetime
from decimal import Decimal
import uuid as _uuid

from app.models.orderMaster import OrderMaster, OrderItem
from app.models.dcMaster import DcMaster, DcItem
from app.models.project import Project
from app.models.item import Item
from app.models.unit import Unit
from app.response import res
from app.cloudinary_uploader import upload_file_to_bunny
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
from app.modules.communication import whatsapp_events as wa
from app.utils.row_lock import locked

MODULE_CODE = "delivery_challan"

PURCHASE_ORDER_TYPE   = "Purchase_Order"
SITE_TRANSFER_TYPE    = "Site_Transfer_Order"


# ══════════════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════════════

def _fmt_date(d):
    if d is None:
        return None
    return d.strftime("%Y-%m-%d")


def _fmt_datetime(d):
    if d is None:
        return None
    return d.strftime("%Y-%m-%d %H:%M")


def _ensure_dc_uuid(dc):
    """Legacy DCs predate the dc_uuid column. Backfill on first read so the
    print button lights up and /print/delivery-challan/[uuid] resolves."""
    if not dc.dc_uuid:
        dc.dc_uuid = str(_uuid.uuid4())
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
    return dc.dc_uuid


def generate_dc_no():
    last = (
        db.session.query(DcMaster.dc_no)
        .order_by(DcMaster.id.desc())
        .first()
    )
    if last:
        try:
            last_serial = int(last[0].replace("DC", ""))
        except Exception:
            last_serial = 440000
    else:
        last_serial = 440000
    return f"DC{last_serial + 1}"


def _pre_issued_dc_qty(order_item_id):
    """Total qty already dispatched in non-rejected DCs for this order item."""
    result = (
        db.session.query(
            func.coalesce(func.sum(DcItem.issue_qty), 0)
        )
        .join(DcMaster, DcMaster.id == DcItem.dc_id)
        .filter(
            DcItem.order_item_id == order_item_id,
            DcMaster.workflow_status.notin_(("Rejected", "Cancelled"))
        )
        .scalar()
    )
    return Decimal(str(result or 0))


# ══════════════════════════════════════════════════════════════════
# 1. GET APPROVED ORDERS  (filter panel)
#    Returns approved orders for a project filtered by order_type
# ══════════════════════════════════════════════════════════════════

def get_approved_orders_for_dc(project_code, order_type):
    try:
        if not project_code or not order_type:
            return res("projectCode and orderType required", [], 400)

        query = (
            OrderMaster.query
            .filter(
                OrderMaster.project_code == project_code,
                OrderMaster.workflow_status == "Approved",
                OrderMaster.status == "Active"
            )
        )

        if order_type == SITE_TRANSFER_TYPE:
            query = query.filter(
                OrderMaster.category_code == SITE_TRANSFER_TYPE
            )
        else:
            # Purchase_Order — any category that is NOT site transfer
            query = query.filter(
                OrderMaster.category_code != SITE_TRANSFER_TYPE
            )

        orders = query.order_by(OrderMaster.id.desc()).all()

        data = [
            {
                "orderId":   o.id,
                "orderNo":   o.order_no,
                "orderDate": _fmt_date(o.order_date),
                "categoryCode": o.category_code,
                "vendorId":  o.vendor_id,
                "vendorName": o.vendor.ledger_name if o.vendor else None,
                "transferProjectSite": o.transfer_project_site,
            }
            for o in orders
        ]

        return res("Orders fetched", data, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 2. GET ORDER ITEMS  (item selection for DC)
#    Shows order items with available qty to dispatch
# ══════════════════════════════════════════════════════════════════

def get_order_items_for_dc(order_id):
    try:
        order = OrderMaster.query.get(order_id)
        if not order:
            return res("Order not found", [], 404)

        result = []

        for oi in order.items:
            already_dispatched = _pre_issued_dc_qty(oi.id)
            order_qty = Decimal(str(oi.qty or 0))
            balance_qty = order_qty - already_dispatched

            if balance_qty <= 0:
                continue

            result.append({
                "orderItemId":  oi.id,
                "itemCode":     oi.item_code,
                "itemName":     oi.item.item_name if oi.item else None,
                "itemUnit":     oi.item.unit.unit_name if oi.item and oi.item.unit else None,
                "orderQty":     float(order_qty),
                "dispatchedQty": float(already_dispatched),
                "balanceQty":   float(balance_qty),
                "issueQty":     float(balance_qty),  # default to full balance
                "stockLocation": oi.location,
            })

        return res("Order items fetched", result, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 3. GET FROM-SIDE DETAILS  (auto-fill)
#    Based on order_type → vendor or transfer project details
# ══════════════════════════════════════════════════════════════════

def get_from_details(order_id, current_project_code):
    try:
        order = OrderMaster.query.get(order_id)
        if not order:
            return res("Order not found", [], 404)

        current_project = Project.query.filter_by(project_code=current_project_code).first()

        if order.category_code == SITE_TRANSFER_TYPE:
            # From = current project, To = transfer destination
            to_proj = order.transfer_site_project
            from_data = {
                "fromType": "project",
                "fromProjectCode": current_project.project_code if current_project else None,
                "fromProjectName": current_project.project_name if current_project else None,
                "fromAddress": current_project.shipping_address if current_project else None,
                "fromGstn": current_project.gstn if current_project else None,
            }
            to_data = {
                "toProjectCode": to_proj.project_code if to_proj else None,
                "toProjectName": to_proj.project_name if to_proj else None,
                "toAddress": to_proj.shipping_address if to_proj else None,
                "toGstn": to_proj.gstn if to_proj else None,
            }
        else:
            vendor = order.vendor
            from_data = {
                "fromType": "vendor",
                "fromVendorId": vendor.id if vendor else None,
                "fromVendorName": vendor.ledger_name if vendor else None,
                "fromAddress": vendor.registered_address if vendor else None,
                "fromGstn": vendor.gstin if vendor else None,
            }
            to_data = {
                "toProjectCode": current_project.project_code if current_project else None,
                "toProjectName": current_project.project_name if current_project else None,
                "toAddress": current_project.shipping_address if current_project else None,
                "toGstn": current_project.gstn if current_project else None,
            }

        return res("From details fetched", [{**from_data, **to_data}], 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 4. CREATE DC
# ══════════════════════════════════════════════════════════════════

def create_dc(data, user_id, files=None):
    try:
        items = data.get("items", [])
        if isinstance(items, str):
            items = json.loads(items)

        if not items:
            return res("No items selected", [], 400)

        order_id            = data.get("orderId")
        order_type          = data.get("orderType")
        current_project_code = data.get("currentProjectCode")

        if not order_id or not order_type or not current_project_code:
            return res("orderId, orderType and currentProjectCode required", [], 400)

        order = OrderMaster.query.get(order_id)
        if not order:
            return res("Order not found", [], 404)

        current_project = Project.query.filter_by(project_code=current_project_code).first()
        if not current_project:
            return res("Current project not found", [], 404)

        # resolve from/to side
        from_vendor_id    = None
        from_project_code = None
        to_project_code   = None
        shipping_from     = data.get("shippingFromAddress")

        if order.category_code == SITE_TRANSFER_TYPE:
            # Site Transfer: FROM = current project, TO = transfer destination
            from_project_code = current_project_code
            to_project_code   = order.transfer_project_site
            if not shipping_from:
                shipping_from = current_project.shipping_address
        else:
            # Purchase Order: FROM = vendor, TO = current project
            from_vendor_id = order.vendor_id
            to_project_code = current_project_code
            if not shipping_from and order.vendor:
                shipping_from = order.vendor.registered_address
        # attached doc upload
        attached_doc = None
        if files:
            doc_file = files.get("attachedDoc")
            if doc_file:
                dc_no_temp = generate_dc_no()

                attached_doc = upload_file_to_bunny(
                    file=doc_file,
                    mainFolder="dc",
                    subFolder=dc_no_temp,
                    fileName="doc"
                )

        dc = DcMaster(
            dc_no=generate_dc_no(),
            dc_uuid=str(_uuid.uuid4()),
            challan_date=data.get("challanDate"),
            order_type=order_type,
            order_id=order_id,
            dispatch_type=data.get("dispatchType"),
            transit_request_id=data.get("transitRequestId") or None,
            from_vendor_id=from_vendor_id,
            from_project_code=from_project_code,
            shipping_from_address=shipping_from,
            to_project_code=to_project_code,
            shipping_to_address=data.get("shippingToAddress"),
            consignee_name=data.get("consigneeName"),
            consignee_gstin=data.get("consigneeGstin"),
            consignee_address=data.get("consigneeAddress"),
            contact_person=data.get("contactPerson"),
            purpose_for_delivery=data.get("purposeForDelivery"),
            delivery_mode=data.get("deliveryMode"),
            transporter_id=(int(data["transporterId"]) if data.get("transporterId") else None),
            lr_no=data.get("lrNo"),
            vehicle_number=data.get("vehicleNumber"),
            driver_name=data.get("driverName"),
            driver_contact_number=data.get("driverContactNumber"),
            driver_license=data.get("driverLicense"),
            eway_bill_number=data.get("ewayBillNumber"),
            eway_bill_date=data.get("ewayBillDate"),
            eway_bill_expiry_date=data.get("ewayBillExpiryDate"),
            attached_doc=attached_doc,
            workflow_status="Draft",
            transit_status="Pending_Dispatch",
            pod_status="Awaited",
            current_level=0,
            locked=False,
            created_by=user_id
        )

        db.session.add(dc)
        db.session.flush()

        for row in items:
            order_item_id = row.get("orderItemId")
            issue_qty     = Decimal(str(row.get("issueQty") or 0))

            if issue_qty <= 0:
                continue

            order_item = OrderItem.query.get(order_item_id)
            if not order_item:
                db.session.rollback()
                return res(f"Order item {order_item_id} not found", [], 404)

            # check balance
            already_dispatched = _pre_issued_dc_qty(order_item_id)
            balance = Decimal(str(order_item.qty or 0)) - already_dispatched

            if issue_qty > balance:
                db.session.rollback()
                return res(
                    f"Only {balance} available for item {order_item.item_code}",
                    [], 400
                )

            db.session.add(DcItem(
                dc_id=dc.id,
                order_item_id=order_item_id,
                item_code=order_item.item_code,
                issue_qty=issue_qty,
                stock_location=row.get("stockLocation") or order_item.location
            ))

        db.session.commit()

        return res("Delivery Challan created", [{"dcId": dc.id, "dcNo": dc.dc_no}], 201)

    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 5. DC LIST
# ══════════════════════════════════════════════════════════════════

def get_dc_list(data):
    try:
        project_code = data.get("projectCode")
        if not project_code:
            return res("projectCode required", [], 400)

        # Site Transfer: current project is FROM, others are TO
        # Purchase Order: current project is TO, others are FROM
        query = DcMaster.query.filter(
            or_(
                (DcMaster.to_project_code == project_code) & (DcMaster.order_type != SITE_TRANSFER_TYPE),
                (DcMaster.from_project_code == project_code) & (DcMaster.order_type == SITE_TRANSFER_TYPE),
            )
        )

        if data.get("orderType"):
            query = query.filter(DcMaster.order_type == data.get("orderType"))

        if data.get("workflowStatus"):
            query = query.filter(DcMaster.workflow_status == data.get("workflowStatus"))

        if data.get("search"):
            query = query.filter(DcMaster.dc_no.ilike(f"%{data.get('search')}%"))

        rows = (paginate_query(query.options(selectinload(DcMaster.from_project), selectinload(DcMaster.from_vendor),
                              selectinload(DcMaster.order), selectinload(DcMaster.to_project),
                              selectinload(DcMaster.transporter), selectinload(DcMaster.items))
                .order_by(DcMaster.id.desc()))[0])

        result = []
        for row in rows:
            # from-side name
            if row.order_type == SITE_TRANSFER_TYPE:
                from_name = row.from_project.project_name if row.from_project else None
            else:
                from_name = row.from_vendor.ledger_name if row.from_vendor else None

            result.append({
                "id":             row.id,
                "createdTs": created_ts(getattr(row, "created_at", None)),
                "dcNo":           row.dc_no,
                "challanDate":    _fmt_date(row.challan_date),
                "orderType":      row.order_type,
                "orderNo":        row.order.order_no if row.order else None,
                "fromName":       from_name,
                "toProjectCode":  row.to_project_code,
                "toProjectName":  row.to_project.project_name if row.to_project else None,
                "purposeForDelivery": row.purpose_for_delivery,
                "noOfItems":      len(row.items),
                "workflowStatus": row.workflow_status,
                "transitStatus":  row.transit_status or "Pending_Dispatch",
                "transporterName":(row.transporter.ledger_name if row.transporter else None),
                "vehicleNo":      row.vehicle_number,
                "lrNo":           row.lr_no,
                "ewayBillNumber": row.eway_bill_number,
            })

        return res("DC list fetched", result, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 6. DC DETAIL
# ══════════════════════════════════════════════════════════════════

def get_dc_detail(dc_id):
    try:
        dc = DcMaster.query.get(dc_id)
        if not dc:
            return res("DC not found", [], 404)

        # from-side
        if dc.order_type == SITE_TRANSFER_TYPE:
            from_data = {
                "fromType":        "project",
                "fromProjectCode": dc.from_project_code,
                "fromProjectName": dc.from_project.project_name if dc.from_project else None,
                "fromClientName":  dc.from_project.client_name if dc.from_project else None,
                "fromGstn":        dc.from_project.gstn if dc.from_project else None,
            }
        else:
            from_data = {
                "fromType":       "vendor",
                "fromVendorId":   dc.from_vendor_id,
                "fromVendorName": dc.from_vendor.ledger_name if dc.from_vendor else None,
                "fromGstn":       dc.from_vendor.gstin if dc.from_vendor else None,
            }

        items = [
            {
                "id":            i.id,
                "orderItemId":   i.order_item_id,
                "itemCode":      i.item_code,
                "itemName":      i.item.item_name if i.item else None,
                "itemUnit":      i.item.unit.unit_name if i.item and i.item.unit else None,
                "issueQty":      float(i.issue_qty or 0),
                "stockLocation": i.stock_location,
                "orderQty":      float(i.order_item.qty or 0) if i.order_item else None,
            }
            for i in dc.items
        ]

        def _user_name(user):
            if not user:
                return None
            return user.username

        dc_uuid_val = _ensure_dc_uuid(dc)
        data = {
            "id":               dc.id,
            "dcNo":             dc.dc_no,
            "dcUuid":           dc_uuid_val,
            "uuid":             dc_uuid_val,
            "challanDate":      _fmt_date(dc.challan_date),
            "orderType":        dc.order_type,
            "orderId":          dc.order_id,
            "orderNo":          dc.order.order_no if dc.order else None,
            "dispatchType":     dc.dispatch_type,
            "transitRequestId": dc.transit_request_id,
            "transitRequestNo": dc.transit_request.tr_no if dc.transit_request else None,
            **from_data,
            "shippingFromAddress": dc.shipping_from_address,
            "toProjectCode":    dc.to_project_code,
            "toProjectName":    dc.to_project.project_name if dc.to_project else None,
            "shippingToAddress": dc.shipping_to_address,
            "consigneeName":    dc.consignee_name,
            "consigneeGstin":   dc.consignee_gstin,
            "consigneeAddress": dc.consignee_address,
            "contactPerson":    dc.contact_person,
            "purposeForDelivery": dc.purpose_for_delivery,
            "deliveryMode":     dc.delivery_mode,
            "transporterId":    dc.transporter_id,
            "transporterName":  (dc.transporter.ledger_name if dc.transporter else None),
            "lrNo":             dc.lr_no,
            "vehicleNumber":    dc.vehicle_number,
            "driverName":       dc.driver_name,
            "driverContactNumber": dc.driver_contact_number,
            "driverLicense":    dc.driver_license,
            "ewayBillNumber":   dc.eway_bill_number,
            "ewayBillDate":     _fmt_date(dc.eway_bill_date),
            "ewayBillExpiryDate": _fmt_date(dc.eway_bill_expiry_date),
            "attachedDoc":      dc.attached_doc,
            "workflowStatus":   dc.workflow_status,
            "transitStatus":    dc.transit_status or "Pending_Dispatch",
            "dispatchDatetime": _fmt_datetime(dc.dispatch_datetime) if hasattr(dc, "dispatch_datetime") else None,
            "deliveryDatetime": _fmt_datetime(dc.delivery_datetime) if hasattr(dc, "delivery_datetime") else None,
            "podFile":          dc.pod_file,
            "podStatus":        dc.pod_status or "Awaited",
            "podUploadedAt":    _fmt_datetime(dc.pod_uploaded_at) if hasattr(dc, "pod_uploaded_at") else None,
            "currentLevel":     dc.current_level,
            "locked":           dc.locked,
            "items":            items,
            "createdBy":        _user_name(dc.creator) if hasattr(dc, "creator") else None,
            "createdAt":        dc.created_at.strftime("%Y-%m-%d %H:%M") if dc.created_at else None,
        }

        return res("DC detail fetched", [data], 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# WORKFLOW PROJECT CODE
#   The "owning" project for approval flow = the project where the DC
#   was created (current project).
#   • Purchase_Order      → to_project_code   (current = receiver)
#   • Site_Transfer_Order → from_project_code (current = sender)
# ══════════════════════════════════════════════════════════════════

def _dc_project_code(dc):
    if dc.order_type == SITE_TRANSFER_TYPE:
        return dc.from_project_code
    return dc.to_project_code


# ══════════════════════════════════════════════════════════════════
# 7. SUBMIT DC
# ══════════════════════════════════════════════════════════════════

def submit_dc(dc_id, submitted_by=None):
    try:
        dc = locked(DcMaster, dc_id)
        if not dc:
            return res("DC not found", [], 404)

        if dc.workflow_status not in ["Draft", "Reback"]:
            return res("DC already submitted", [], 400)

        if not dc.items:
            return res("DC has no items", [], 400)

        project_code = _dc_project_code(dc)

        allowed = is_creator(project_code, MODULE_CODE, submitted_by)
        if not allowed:
            return res("You are not DC creator", [], 403)

        if dc.workflow_status == "Reback":
            dc.current_level = 0

        first_level = get_first_approver(project_code, MODULE_CODE)

        if not first_level:
            dc.workflow_status = "Approved"
            dc.locked = True
            dc.approved_by = submitted_by
            dc.submitted_at = datetime.utcnow()
            dc.final_approved_at = datetime.utcnow()
        else:
            dc.workflow_status = f"Pending_L{first_level.level_no}"
            dc.current_level = first_level.level_no
            dc.locked = True
            dc.submitted_at = datetime.utcnow()

        create_history(
            project_code=project_code,
            module_code=MODULE_CODE,
            record_id=dc.id,
            level_no=dc.current_level,
            action="SUBMIT",
            action_by=submitted_by
        )

        dc.submitted_by = submitted_by
        dc.updated_by = submitted_by
        dc.updated_at = datetime.utcnow()

        if dc.workflow_status == "Reback":
            dc.correction_sent_at = None

        db.session.commit()

        try:
            submitter = User.query.get(submitted_by)
            submitter_name = submitter.username if submitter else str(submitted_by)
            if first_level:
                wa.on_submit(
                    module_code="dc",
                    doc_no=dc.dc_no,
                    uuid=str(dc.id),
                    project_code=project_code,
                    submitter_name=submitter_name,
                    approver_user=first_level.user,
                    current_level=first_level.level_no,
                    record_id=dc.id,
                )
        except Exception:
            pass

        return res(
            "DC submitted successfully",
            {
                "dcId": dc.id,
                "dcNo": dc.dc_no,
                "workflowStatus": dc.workflow_status
            },
            200
        )

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)

    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 8. APPROVE DC
# ══════════════════════════════════════════════════════════════════

def approve_dc(dc_id, approved_by=None, comments=None):
    try:
        dc = locked(DcMaster, dc_id)
        if not dc:
            return res("DC not found", [], 404)

        if not dc.workflow_status.startswith("Pending"):
            return res("DC not pending", [], 400)

        project_code = _dc_project_code(dc)

        allowed = is_current_approver(
            project_code,
            MODULE_CODE,
            dc.current_level,
            approved_by
        )

        if not allowed:
            return res("You are not current approver", [], 403)

        gap = get_gap_level(project_code, MODULE_CODE, dc.current_level)
        if gap:
            return res(f"L{gap} is not assigned. Please assign it before approving.", [], 400)

        next_level = get_next_approver(
            project_code,
            MODULE_CODE,
            dc.current_level
        )

        if next_level:
            create_history(
                project_code=project_code,
                module_code=MODULE_CODE,
                record_id=dc.id,
                level_no=dc.current_level,
                action="APPROVE",
                action_by=approved_by,
                comments=comments
            )
            dc.current_level = next_level.level_no
            dc.workflow_status = f"Pending_L{next_level.level_no}"
        else:
            create_history(
                project_code=project_code,
                module_code=MODULE_CODE,
                record_id=dc.id,
                level_no=dc.current_level,
                action="FINAL_APPROVE",
                action_by=approved_by,
                comments=comments
            )
            dc.workflow_status = "Approved"
            dc.locked = True
            dc.approved_by = approved_by
            dc.final_approved_at = datetime.utcnow()

        dc.updated_by = approved_by
        dc.updated_at = datetime.utcnow()

        db.session.commit()

        try:
            approver_user = User.query.get(approved_by)
            approver_name = approver_user.username if approver_user else str(approved_by)
            if next_level:
                wa.on_approve(
                    module_code="dc",
                    doc_no=dc.dc_no,
                    uuid=str(dc.id),
                    project_code=project_code,
                    approver_name=approver_name,
                    prev_level=dc.current_level,
                    next_approver_user=next_level.user,
                    next_level=next_level.level_no,
                    record_id=dc.id,
                )
            else:
                creator_user = User.query.get(dc.created_by)
                wa.on_final_approve(
                    module_code="dc",
                    doc_no=dc.dc_no,
                    uuid=str(dc.id),
                    project_code=project_code,
                    approver_name=approver_name,
                    creator_user=creator_user,
                    record_id=dc.id,
                )
        except Exception:
            pass

        return res(
            "DC approved successfully",
            {
                "dcId": dc.id,
                "workflowStatus": dc.workflow_status,
                "currentLevel": dc.current_level
            },
            200
        )

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)

    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 9. REBACK DC (send for correction)
# ══════════════════════════════════════════════════════════════════

def reback_dc(dc_id, reback_by=None, comments=None):
    try:
        dc = locked(DcMaster, dc_id)
        if not dc:
            return res("DC not found", [], 404)

        if not dc.workflow_status.startswith("Pending"):
            return res("DC not pending", [], 400)

        if not comments:
            return res("Comments required", [], 400)

        project_code = _dc_project_code(dc)

        allowed = is_current_approver(
            project_code,
            MODULE_CODE,
            dc.current_level,
            reback_by
        )

        if not allowed:
            return res("You are not current approver", [], 403)

        dc.workflow_status = "Reback"
        dc.locked = False
        dc.correction_sent_at = datetime.utcnow()
        dc.updated_by = reback_by
        dc.updated_at = datetime.utcnow()

        create_history(
            project_code=project_code,
            module_code=MODULE_CODE,
            record_id=dc.id,
            level_no=dc.current_level,
            action="REBACK",
            action_by=reback_by,
            comments=comments
        )

        db.session.commit()

        try:
            reback_user = User.query.get(reback_by)
            reback_name = reback_user.username if reback_user else str(reback_by)
            creator_user = User.query.get(dc.created_by)
            wa.on_reback(
                module_code="dc",
                doc_no=dc.dc_no,
                uuid=str(dc.id),
                project_code=project_code,
                approver_name=reback_name,
                creator_user=creator_user,
                comments=comments,
                record_id=dc.id,
            )
        except Exception:
            pass

        return res(
            "DC sent for correction",
            {"dcId": dc.id, "workflowStatus": dc.workflow_status},
            200
        )

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)

    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 10. REJECT DC
# ══════════════════════════════════════════════════════════════════

def reject_dc(dc_id, rejected_by=None, comments=None):
    try:
        dc = locked(DcMaster, dc_id)
        if not dc:
            return res("DC not found", [], 404)

        if not dc.workflow_status.startswith("Pending"):
            return res("DC not pending", [], 400)

        if not comments:
            return res("Comments required", [], 400)

        project_code = _dc_project_code(dc)

        allowed = is_current_approver(
            project_code,
            MODULE_CODE,
            dc.current_level,
            rejected_by
        )

        if not allowed:
            return res("You are not current approver", [], 403)

        dc.workflow_status = "Rejected"
        dc.locked = True
        dc.rejected_at = datetime.utcnow()
        dc.rejected_by = rejected_by
        dc.status = "Inactive"
        dc.updated_by = rejected_by
        dc.updated_at = datetime.utcnow()

        create_history(
            project_code=project_code,
            module_code=MODULE_CODE,
            record_id=dc.id,
            level_no=dc.current_level,
            action="REJECT",
            action_by=rejected_by,
            comments=comments
        )

        db.session.commit()

        try:
            rejected_user = User.query.get(rejected_by)
            rejected_name = rejected_user.username if rejected_user else str(rejected_by)
            creator_user = User.query.get(dc.created_by)
            wa.on_reject(
                module_code="dc",
                doc_no=dc.dc_no,
                uuid=str(dc.id),
                project_code=project_code,
                approver_name=rejected_name,
                creator_user=creator_user,
                comments=comments,
                record_id=dc.id,
            )
        except Exception:
            pass

        return res(
            "DC rejected",
            {"dcId": dc.id, "workflowStatus": dc.workflow_status},
            200
        )

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)

    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 11. DC HISTORY
# ══════════════════════════════════════════════════════════════════

def get_dc_history(dc_id):
    try:
        dc = DcMaster.query.get(dc_id)
        if not dc:
            return res("DC not found", [], 404)

        rows = get_history(MODULE_CODE, dc.id)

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

        project_code = _dc_project_code(dc)
        steps = get_approval_steps(
            project_code,
            MODULE_CODE,
            dc,
            rows
        )

        return res("DC history fetched", {
            "workflowStatus": dc.workflow_status,
            "currentLevel":   dc.current_level,
            "approvalSteps":  steps,
            "history":        data,
        }, 200)

    except Exception as e:
        return res(str(e), [], 500)


def get_dc_my_approval_status(dc_id, user_id):
    try:
        dc = DcMaster.query.get(dc_id)
        if not dc:
            return res("DC not found", [], 404)
        data = get_my_approval_status(_dc_project_code(dc), MODULE_CODE, dc, user_id)
        return res("Approval status", data, 200)
    except Exception as e:
        return res(str(e), [], 500)


def delete_dc(dc_id):
    try:
        dc = locked(DcMaster, dc_id)
        if not dc:
            return res("DC not found", [], 404)
        if dc.locked:
            return res("Only draft DC can be deleted", [], 400)
        DcItem.query.filter_by(dc_id=dc.id).delete()
        db.session.delete(dc)
        db.session.commit()
        from app.modules.delete_manager.service import auto_complete_check
        auto_complete_check("DC", dc_id)
        return res("DC deleted successfully", [], 200)
    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# UPDATE DC (Draft / Reback only)
# ══════════════════════════════════════════════════════════════════

def update_dc(dc_id, data, user_id, files=None):
    try:
        dc = locked(DcMaster, dc_id)
        if not dc:
            return res("DC not found", [], 404)
        if dc.locked:
            return res("Cannot edit a locked DC", [], 400)
        if dc.workflow_status not in ("Draft", "Reback"):
            return res("Only Draft or Reback DCs can be edited", [], 400)

        if files:
            doc_file = files.get("attachedDoc")
            if doc_file:
                dc.attached_doc = upload_file_to_bunny(
                    file=doc_file, mainFolder="dc",
                    subFolder=dc.dc_no, fileName="doc"
                )
        if str(data.get("clearAttachedDoc", "")).lower() == "true":
            dc.attached_doc = None

        dc.challan_date           = data.get("challanDate") or dc.challan_date
        if "dispatchType" in data:     dc.dispatch_type = data.get("dispatchType") or dc.dispatch_type
        if "consigneeName" in data:    dc.consignee_name = data.get("consigneeName", dc.consignee_name)
        if "consigneeGstin" in data:   dc.consignee_gstin = data.get("consigneeGstin", dc.consignee_gstin)
        if "consigneeAddress" in data: dc.consignee_address = data.get("consigneeAddress", dc.consignee_address)
        if "transporterId" in data:
            t = data.get("transporterId")
            dc.transporter_id = int(t) if t else None
        if "lrNo" in data:             dc.lr_no = data.get("lrNo", dc.lr_no)
        if "driverLicense" in data:    dc.driver_license = data.get("driverLicense", dc.driver_license)
        dc.contact_person         = data.get("contactPerson", dc.contact_person)
        dc.purpose_for_delivery   = data.get("purposeForDelivery", dc.purpose_for_delivery)
        dc.delivery_mode          = data.get("deliveryMode", dc.delivery_mode)
        dc.vehicle_number         = data.get("vehicleNumber", dc.vehicle_number)
        dc.driver_name            = data.get("driverName", dc.driver_name)
        dc.driver_contact_number  = data.get("driverContactNumber", dc.driver_contact_number)
        dc.eway_bill_number       = data.get("ewayBillNumber", dc.eway_bill_number)
        dc.eway_bill_date         = data.get("ewayBillDate") or dc.eway_bill_date
        dc.eway_bill_expiry_date  = data.get("ewayBillExpiryDate") or dc.eway_bill_expiry_date
        dc.shipping_from_address  = data.get("shippingFromAddress", dc.shipping_from_address)
        dc.shipping_to_address    = data.get("shippingToAddress", dc.shipping_to_address)
        dc.transit_request_id     = data.get("transitRequestId") or dc.transit_request_id
        dc.updated_by             = user_id
        dc.updated_at             = datetime.utcnow()

        items = data.get("items", [])
        if isinstance(items, str):
            items = json.loads(items)

        if items:
            DcItem.query.filter_by(dc_id=dc.id).delete()
            db.session.flush()

            for row in items:
                order_item_id = row.get("orderItemId")
                issue_qty = Decimal(str(row.get("issueQty") or 0))
                if issue_qty <= 0:
                    continue

                order_item = OrderItem.query.get(order_item_id)
                if not order_item:
                    db.session.rollback()
                    return res(f"Order item {order_item_id} not found", [], 404)

                # Balance check: exclude current DC from calc
                already = (
                    db.session.query(func.coalesce(func.sum(DcItem.issue_qty), 0))
                    .join(DcMaster, DcMaster.id == DcItem.dc_id)
                    .filter(
                        DcItem.order_item_id == order_item_id,
                        DcMaster.workflow_status.notin_(("Rejected", "Cancelled")),
                        DcMaster.id != dc_id,
                    )
                    .scalar()
                )
                balance = Decimal(str(order_item.qty or 0)) - Decimal(str(already or 0))
                if issue_qty > balance:
                    db.session.rollback()
                    return res(f"Only {balance} available for item {order_item.item_code}", [], 400)

                db.session.add(DcItem(
                    dc_id=dc.id,
                    order_item_id=order_item_id,
                    item_code=order_item.item_code,
                    issue_qty=issue_qty,
                    stock_location=row.get("stockLocation") or order_item.location,
                ))

        db.session.commit()
        return res("Delivery Challan updated", [{"dcId": dc.id, "dcNo": dc.dc_no}], 200)

    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# DC PRINT (by UUID)
# ══════════════════════════════════════════════════════════════════

def get_dc_print_detail(dc_uuid):
    try:
        dc = DcMaster.query.filter_by(dc_uuid=dc_uuid).first()
        if not dc:
            return res("Delivery Challan not found", [], 404)
        return get_dc_detail(dc.id)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# DC TRANSIT STATUS — operational, permission-gated (no approval)
# ══════════════════════════════════════════════════════════════════

VALID_TRANSIT_STATUSES = (
    "Pending_Dispatch", "Dispatched", "In_Transit",
    "Delivered", "RTO",
)


def update_dc_transit_status(dc_id, new_status, user_id):
    try:
        if new_status not in VALID_TRANSIT_STATUSES:
            return res(
                f"Invalid transit status. Allowed: {', '.join(VALID_TRANSIT_STATUSES)}",
                [], 400,
            )
        dc = locked(DcMaster, dc_id)
        if not dc:
            return res("Delivery Challan not found", [], 404)
        if dc.workflow_status != "Approved":
            return res(
                "Transit status can only be updated on Approved Delivery Challans",
                [], 400,
            )

        dc.transit_status = new_status
        if new_status == "Dispatched" and not dc.dispatch_datetime:
            dc.dispatch_datetime = datetime.utcnow()
        if new_status == "Delivered":
            dc.delivery_datetime = datetime.utcnow()
        dc.updated_by = user_id
        dc.updated_at = datetime.utcnow()

        create_history(
            project_code=_dc_project_code(dc),
            module_code=MODULE_CODE,
            record_id=dc.id,
            level_no=None,
            action="TRANSIT_STATUS",
            action_by=user_id,
            comments=new_status.replace("_", " "),
        )
        db.session.commit()
        return res(
            f"Transit status updated to {new_status}",
            {"transitStatus": new_status},
            200,
        )
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# DC POD (Proof of Delivery) UPLOAD + VERIFY
# ══════════════════════════════════════════════════════════════════

def upload_dc_pod(dc_id, pod_file, user_id):
    try:
        dc = DcMaster.query.get(dc_id)
        if not dc:
            return res("Delivery Challan not found", [], 404)
        if dc.workflow_status != "Approved":
            return res("POD can only be uploaded on Approved DCs", [], 400)
        if not pod_file:
            return res("POD file is required", [], 400)

        pod_url = upload_file_to_bunny(
            file=pod_file,
            mainFolder="dc_pod",
            subFolder=dc.dc_no,
            fileName="pod",
        )
        dc.pod_file = pod_url
        dc.pod_status = "Uploaded"
        dc.pod_uploaded_at = datetime.utcnow()
        if not dc.delivery_datetime:
            dc.delivery_datetime = datetime.utcnow()
        if dc.transit_status != "Delivered":
            dc.transit_status = "Delivered"
        dc.updated_by = user_id
        dc.updated_at = datetime.utcnow()

        create_history(
            project_code=_dc_project_code(dc),
            module_code=MODULE_CODE,
            record_id=dc.id,
            level_no=None,
            action="POD_UPLOADED",
            action_by=user_id,
        )
        db.session.commit()
        return res("POD uploaded", {"podFile": pod_url, "podStatus": "Uploaded"}, 200)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def verify_dc_pod(dc_id, user_id):
    try:
        dc = DcMaster.query.get(dc_id)
        if not dc:
            return res("Delivery Challan not found", [], 404)
        if not dc.pod_file:
            return res("No POD uploaded yet", [], 400)
        dc.pod_status = "Verified"
        dc.updated_by = user_id
        dc.updated_at = datetime.utcnow()
        create_history(
            project_code=_dc_project_code(dc),
            module_code=MODULE_CODE,
            record_id=dc.id,
            level_no=None,
            action="POD_VERIFIED",
            action_by=user_id,
        )
        db.session.commit()
        return res("POD verified", {"podStatus": "Verified"}, 200)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)

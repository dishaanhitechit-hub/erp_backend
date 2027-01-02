from app.utils.date_utils import created_ts
from decimal import Decimal
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import selectinload
from app.extensions import db
from app.utils.pagination import paginate_query
from datetime import datetime
import uuid as _uuid_lib

from app.models.brrMaster import BrrMaster
from app.models.orderMaster import OrderMaster
from app.models.ORDER_projectwork import ProjectWorkOrderMaster
from app.models.brbMaster import BrbMaster
from app.modules.billing.constants import get_billing_type
from app.response import res
from app.utils.date_utils import parse_date
from app.cloudinary_uploader import upload_file_to_bunny, delete_file_from_storage
from app.models.user import User
from app.modules.communication import whatsapp_events as wa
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

_MODULE = "bill_receive_register"


def _fmt_date(d):
    if d is None:
        return None
    try:
        if isinstance(d, datetime):
            return d.strftime("%Y-%m-%d %H:%M")
        return d.strftime("%Y-%m-%d")
    except (ValueError, OverflowError):
        return None



def generate_brr_no():
    last = (
        db.session.query(BrrMaster.brr_no)
        .order_by(BrrMaster.id.desc())
        .with_for_update()
        .first()
    )
    if last:
        try:
            last_serial = int(last[0])
        except Exception:
            last_serial = 900000
    else:
        last_serial = 900000
    return str(last_serial + 1)


# ══════════════════════════════════════════════════════════════════
# 1. GET ORDERS BY VENDOR (filter panel)
# ══════════════════════════════════════════════════════════════════

def get_orders_by_vendor(data):
    try:
        vendor_id     = data.get("vendorId")
        project_code  = data.get("projectCode")
        order_category = data.get("orderCategory")

        if not vendor_id:
            return res("vendorId required", [], 400)
        if not project_code:
            return res("projectCode required", [], 400)

        billing_type = get_billing_type(order_category) if order_category else None

        result = []

        if billing_type == "SRN":
            # SRN categories → pw_order_master
            query = ProjectWorkOrderMaster.query.filter(
                ProjectWorkOrderMaster.vendor_id     == vendor_id,
                ProjectWorkOrderMaster.project_code  == project_code,
                ProjectWorkOrderMaster.workflow_status == "Approved",
            )
            if order_category:
                query = query.filter(ProjectWorkOrderMaster.category_code == order_category)
            rows = query.order_by(ProjectWorkOrderMaster.id.desc()).all()
            result = [
                {
                    "id":           row.id,
                    "orderNo":      row.order_no,
                    "orderDate":    _fmt_date(row.order_date),
                    "categoryCode": row.category_code,
                    "basicAmount":  float(row.basic_amount or 0),
                    "totalAmount":  float(row.total_amount or 0),
                    "billingType":  "SRN",
                }
                for row in rows
            ]

        elif billing_type == "GRN":
            # GRN categories → order_master
            query = OrderMaster.query.filter(
                OrderMaster.vendor_id     == vendor_id,
                OrderMaster.project_code  == project_code,
                OrderMaster.workflow_status == "Approved",
            )
            if order_category:
                query = query.filter(OrderMaster.category_code == order_category)
            rows = query.order_by(OrderMaster.id.desc()).all()
            result = [
                {
                    "id":           row.id,
                    "orderNo":      row.order_no,
                    "orderDate":    _fmt_date(row.order_date),
                    "categoryCode": row.category_code,
                    "basicAmount":  float(row.basic_amount or 0),
                    "totalAmount":  float(row.total_amount or 0),
                    "billingType":  "GRN",
                }
                for row in rows
            ]

        else:
            # No category filter → query both tables and merge
            grn_rows = OrderMaster.query.filter(
                OrderMaster.vendor_id     == vendor_id,
                OrderMaster.project_code  == project_code,
                OrderMaster.workflow_status == "Approved",
            ).order_by(OrderMaster.id.desc()).all()

            srn_rows = ProjectWorkOrderMaster.query.filter(
                ProjectWorkOrderMaster.vendor_id     == vendor_id,
                ProjectWorkOrderMaster.project_code  == project_code,
                ProjectWorkOrderMaster.workflow_status == "Approved",
            ).order_by(ProjectWorkOrderMaster.id.desc()).all()

            result = [
                {
                    "id":           row.id,
                    "orderNo":      row.order_no,
                    "orderDate":    _fmt_date(row.order_date),
                    "categoryCode": row.category_code,
                    "basicAmount":  float(row.basic_amount or 0),
                    "totalAmount":  float(row.total_amount or 0),
                    "billingType":  "GRN",
                }
                for row in grn_rows
            ] + [
                {
                    "id":           row.id,
                    "orderNo":      row.order_no,
                    "orderDate":    _fmt_date(row.order_date),
                    "categoryCode": row.category_code,
                    "basicAmount":  float(row.basic_amount or 0),
                    "totalAmount":  float(row.total_amount or 0),
                    "billingType":  "SRN",
                }
                for row in srn_rows
            ]

        return res("Orders fetched", result, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 2. CREATE BRR
# ══════════════════════════════════════════════════════════════════

def create_brr(data, user_id, files=None):
    try:
        allowed = is_creator(data.get("projectCode"), _MODULE, user_id)
        if not allowed:
            return res("You are not BRR creator", [], 403)

        brr_no = generate_brr_no()

        basic  = Decimal(str(data.get("basicAmount") or 0))
        gst    = Decimal(str(data.get("gstAmount")   or 0))
        total  = basic + gst

        # ── file upload ────────────────────────────────────────
        attached_doc = None
        if files:
            doc_file = files.get("attachedDoc")
            if doc_file:
                attached_doc = upload_file_to_bunny(
                    file       = doc_file,
                    mainFolder = "brr",
                    subFolder  = brr_no,
                    fileName   = "attached_doc"
                )

        order_category = data.get("orderCategory")
        billing_type   = get_billing_type(order_category)
        order_id_val   = data.get("orderId") or None

        brr = BrrMaster(
            brr_no             = brr_no,
            brr_date           = datetime.utcnow().date(),
            project_code       = data.get("projectCode"),
            vendor_id          = data.get("vendorId"),
            order_category     = order_category,
            order_type         = billing_type,
            order_id           = order_id_val if billing_type == "GRN" else None,
            pw_order_id        = order_id_val if billing_type == "SRN" else None,
            party_bill_no      = data.get("partyBillNo"),
            party_date         = parse_date(data.get("partyDate"),      "partyDate"),
            received_category  = data.get("receivedCategory"),
            submitted_by_name  = data.get("submittedByName"),
            submission_date    = parse_date(data.get("submissionDate"), "submissionDate"),
            received_through   = data.get("receivedThrough"),
            received_reference = data.get("receivedReference"),
            basic_amount       = basic,
            gst_amount         = gst,
            total_amount       = total,
            attached_doc       = attached_doc,
            workflow_status    = "Draft",
            current_level      = 0,
            locked             = False,
            created_by         = user_id,
            brr_uuid           = str(_uuid_lib.uuid4()),
        )

        db.session.add(brr)
        db.session.commit()

        return res(
            "BRR created",
            {"brrId": brr.id, "brrNo": brr.brr_no, "attachedDoc": brr.attached_doc},
            201
        )

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 3. BRR LIST
# ══════════════════════════════════════════════════════════════════

def get_brr_list(data):
    try:
        if not data.get("projectCode"):
            return res("projectCode required", [], 400)

        query = BrrMaster.query.filter(
            BrrMaster.project_code == data.get("projectCode")
        )

        if data.get("vendorId"):
            query = query.filter(BrrMaster.vendor_id == data.get("vendorId"))

        if data.get("workflowStatus"):
            query = query.filter(BrrMaster.workflow_status == data.get("workflowStatus"))

        if data.get("search"):
            query = query.filter(BrrMaster.brr_no.ilike(f"%{data.get('search')}%"))

        rows = (paginate_query(query.options(selectinload(BrrMaster.vendor), selectinload(BrrMaster.order),
                              selectinload(BrrMaster.pw_order))
                .order_by(BrrMaster.id.desc()))[0])

        # 1 BRR → 1 BRB: the latest BRB (non-rejected preferred; fallback to latest rejected)
        latest, latest_active = {}, {}
        for b in (BrbMaster.query.options(selectinload(BrbMaster.items))
                  .filter(BrbMaster.brr_id.in_([r.id for r in rows]))
                  .order_by(BrbMaster.id.desc())):
            latest.setdefault(b.brr_id, b)
            if b.workflow_status is not None and b.workflow_status not in ("Rejected", "Cancelled"):
                latest_active.setdefault(b.brr_id, b)

        result = []
        for row in rows:
            brb = latest_active.get(row.id) or latest.get(row.id)

            brb_payload = {
                "brbId":          brb.id,
                "brbNo":          brb.brb_no,
                "brbDate":        _fmt_date(brb.brb_date),
                "billingType":    brb.billing_type,
                "workflowStatus": brb.workflow_status,
                "basicAmount":    float(brb.basic_amount or 0),
                "gstAmount":      float(brb.gst_amount   or 0),
                "totalAmount":    float(brb.total_amount  or 0),
                "itemCount":      len(brb.items),
            } if brb else None

            order_obj = row.order if row.order_type == "GRN" else row.pw_order

            result.append({
                "createdTs":      created_ts(row.created_at),
                "id":             row.id,
                "brrNo":          row.brr_no,
                "brrDate":        _fmt_date(row.brr_date),
                "projectCode":    row.project_code,
                "partyName":      row.vendor.ledger_name if row.vendor else None,
                "orderCategory":  row.order_category,
                "orderType":      row.order_type,
                "orderNo":        order_obj.order_no   if order_obj else None,
                "orderDate":      _fmt_date(order_obj.order_date) if order_obj else None,
                "partyBillNo":    row.party_bill_no,
                "basicAmount":    float(row.basic_amount or 0),
                "gstAmount":      float(row.gst_amount   or 0),
                "totalAmount":    float(row.total_amount or 0),
                "workflowStatus": row.workflow_status,
                "partyDate":      _fmt_date(row.party_date),
                "bookedAmount":   row.booked_amount,
                "brb":            brb_payload,
            })

        return res("BRR list fetched", result, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 4. BRR DETAILS
# ══════════════════════════════════════════════════════════════════

def get_brr_details(brr_id):
    try:
        brr = BrrMaster.query.get(brr_id)
        if not brr:
            return res("BRR not found", [], 404)

        order_obj = brr.order if brr.order_type == "GRN" else brr.pw_order

        # Lazily generate UUID for BRRs created before this column existed
        if not brr.brr_uuid:
            brr.brr_uuid = str(_uuid_lib.uuid4())
            db.session.commit()

        data = {
            "id":                brr.id,
            "uuid":              brr.brr_uuid,
            "brrNo":             brr.brr_no,
            "brrDate":           _fmt_date(brr.brr_date),
            "projectCode":       brr.project_code,
            "vendorId":          brr.vendor_id,
            "partyName":         brr.vendor.ledger_name        if brr.vendor else None,
            "partyAddress":      brr.vendor.registered_address if brr.vendor else None,
            "partyGstn":         brr.vendor.gstin              if brr.vendor else None,
            "orderCategory":     brr.order_category,
            "orderType":         brr.order_type,
            "orderId":           brr.order_id if brr.order_type == "GRN" else brr.pw_order_id,
            "orderNo":           order_obj.order_no              if order_obj else None,
            "orderDate":         _fmt_date(order_obj.order_date) if order_obj else None,
            "partyBillNo":       brr.party_bill_no,
            "partyDate":         _fmt_date(brr.party_date),
            "receivedCategory":  brr.received_category,
            "submittedByName":       brr.submitted_by_name,
            "submissionDate":    _fmt_date(brr.submission_date),
            "receivedThrough":   brr.received_through,
            "receivedReference": brr.received_reference,
            "basicAmount":       float(brr.basic_amount or 0),
            "gstAmount":         float(brr.gst_amount   or 0),
            "totalAmount":       float(brr.total_amount  or 0),
            "attachedDoc":       brr.attached_doc,
            "workflowStatus":    brr.workflow_status,
            "currentLevel":      brr.current_level,
            "locked":            brr.locked,
        }

        # Attach the single BRB (non-Rejected preferred)
        active_brb = (
            BrbMaster.query
            .filter(BrbMaster.brr_id == brr.id, BrbMaster.workflow_status.notin_(("Rejected", "Cancelled")))
            .order_by(BrbMaster.id.desc())
            .first()
        )
        brb = active_brb or BrbMaster.query.filter_by(brr_id=brr.id).order_by(BrbMaster.id.desc()).first()
        data["brb"] = {
            "brbId":          brb.id,
            "brbNo":          brb.brb_no,
            "brbDate":        _fmt_date(brb.brb_date),
            "workflowStatus": brb.workflow_status,
            "basicAmount":    float(brb.basic_amount or 0),
            "gstAmount":      float(brb.gst_amount   or 0),
            "totalAmount":    float(brb.total_amount  or 0),
        } if brb else None

        return res("BRR details fetched", data, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


def get_brr_by_uuid(brr_uuid):
    try:
        brr = BrrMaster.query.filter_by(brr_uuid=brr_uuid).first()
        if not brr:
            return res("BRR not found", [], 404)

        # ── vendor ────────────────────────────────────────────────
        vendor_info = None
        if brr.vendor:
            v = brr.vendor
            vendor_info = {
                "ledgerName":        v.ledger_name            if hasattr(v, "ledger_name")        else None,
                "registeredAddress": v.registered_address     if hasattr(v, "registered_address") else None,
                "gstin":             v.gstin                  if hasattr(v, "gstin")              else None,
            }

        # ── order ─────────────────────────────────────────────────
        order_obj = brr.order if brr.order_type == "GRN" else brr.pw_order
        order_info = None
        if order_obj:
            order_info = {
                "orderNo":   order_obj.order_no              if hasattr(order_obj, "order_no")   else None,
                "orderDate": _fmt_date(order_obj.order_date) if hasattr(order_obj, "order_date") else None,
            }

        # ── users ─────────────────────────────────────────────────
        _uname = lambda rel: rel.username if rel else None

        data = {
            "id":                brr.id,
            "uuid":              brr.brr_uuid,
            "brrNo":             brr.brr_no,
            "brrDate":           _fmt_date(brr.brr_date),
            "projectCode":       brr.project_code,
            "vendorId":          brr.vendor_id,
            "partyName":         vendor_info["ledgerName"]        if vendor_info else None,
            "partyAddress":      vendor_info["registeredAddress"] if vendor_info else None,
            "partyGstn":         vendor_info["gstin"]             if vendor_info else None,
            "orderCategory":     brr.order_category,
            "orderType":         brr.order_type,
            "orderNo":           order_info["orderNo"]   if order_info else None,
            "orderDate":         order_info["orderDate"] if order_info else None,
            "partyBillNo":       brr.party_bill_no,
            "partyDate":         _fmt_date(brr.party_date),
            "receivedCategory":  brr.received_category,
            "submittedByName":   brr.submitted_by_name,
            "submissionDate":    _fmt_date(brr.submission_date),
            "receivedThrough":   brr.received_through,
            "receivedReference": brr.received_reference,
            "basicAmount":       float(brr.basic_amount  or 0),
            "gstAmount":         float(brr.gst_amount    or 0),
            "totalAmount":       float(brr.total_amount  or 0),
            "workflowStatus":    brr.workflow_status,
            "createdBy":         _uname(brr.creator),
            "createdAt":         _fmt_date(brr.created_at),
            "approvedBy":        _uname(brr.approver),
            "finalApprovedAt":   _fmt_date(brr.final_approved_at),
        }

        return res("BRR fetched", data, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 5. EDIT BRR
# ══════════════════════════════════════════════════════════════════

def edit_brr(brr_id, data, user_id, files=None):
    try:
        brr = locked(BrrMaster, brr_id)
        if not brr:
            return res("BRR not found", [], 404)

        if brr.locked:
            return res("BRR cannot be edited", [], 400)

        if brr.workflow_status not in ["Draft", "Reback"]:
            return res("Only Draft or Reback BRR can be edited", [], 400)

        allowed = is_creator(brr.project_code, _MODULE, user_id)
        if not allowed:
            return res("You are not BRR creator", [], 403)

        # Validate and parse date fields before the generic update loop
        if data.get("partyDate") is not None:
            data["partyDate"] = parse_date(data["partyDate"], "partyDate")
        if data.get("submissionDate") is not None:
            data["submissionDate"] = parse_date(data["submissionDate"], "submissionDate")

        fields = [
            ("vendorId",          "vendor_id"),
            ("partyBillNo",       "party_bill_no"),
            ("partyDate",         "party_date"),
            ("receivedCategory",  "received_category"),
            ("submittedByName",   "submitted_by_name"),
            ("submissionDate",    "submission_date"),
            ("receivedThrough",   "received_through"),
            ("receivedReference", "received_reference"),
        ]
        for key, attr in fields:
            if data.get(key) is not None:
                setattr(brr, attr, data.get(key) or None)

        # Category or order changed — derive type and route to correct FK column
        new_category = data.get("orderCategory")
        new_order_id = data.get("orderId")
        if new_category is not None:
            brr.order_category = new_category or None
            billing_type       = get_billing_type(brr.order_category)
            brr.order_type     = billing_type
            order_id_val       = (new_order_id or None) if new_order_id is not None else None
            brr.order_id       = order_id_val if billing_type == "GRN" else None
            brr.pw_order_id    = order_id_val if billing_type == "SRN" else None
        elif new_order_id is not None:
            order_id_val    = new_order_id or None
            billing_type    = brr.order_type or get_billing_type(brr.order_category)
            brr.order_id    = order_id_val if billing_type == "GRN" else brr.order_id
            brr.pw_order_id = order_id_val if billing_type == "SRN" else brr.pw_order_id

        if data.get("basicAmount") is not None or data.get("gstAmount") is not None:
            basic = Decimal(str(data.get("basicAmount") or brr.basic_amount or 0))
            gst   = Decimal(str(data.get("gstAmount")   or brr.gst_amount   or 0))
            brr.basic_amount = basic
            brr.gst_amount   = gst
            brr.total_amount = basic + gst

        # ── file update ────────────────────────────────────────
        doc_file = files.get("attachedDoc") if files else None
        if doc_file:
            if brr.attached_doc:
                delete_file_from_storage(brr.attached_doc)
            import time as _time
            brr.attached_doc = upload_file_to_bunny(
                file       = doc_file,
                mainFolder = "brr",
                subFolder  = brr.brr_no,
                fileName   = f"attached_doc_{int(_time.time())}"
            )
        elif data.get("clearAttachedDoc") == "true":
            delete_file_from_storage(brr.attached_doc)
            brr.attached_doc = None

        if brr.workflow_status == "Reback":
            brr.correction_sent_at = None

        brr.updated_by = user_id
        brr.updated_at = datetime.utcnow()

        db.session.commit()

        return res("BRR updated", {"brrId": brr.id, "brrNo": brr.brr_no, "attachedDoc": brr.attached_doc}, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 6. SUBMIT BRR
# ══════════════════════════════════════════════════════════════════

def submit_brr(brr_id, submitted_by=None):
    try:
        brr = locked(BrrMaster, brr_id)
        if not brr:
            return res("BRR not found", [], 404)

        if brr.workflow_status not in ["Draft", "Reback"]:
            return res("BRR already submitted", [], 400)

        if brr.workflow_status == "Reback":
            brr.current_level = 0

        first_level = get_first_approver(brr.project_code, _MODULE)

        if not first_level:
            brr.workflow_status   = "Approved"
            brr.locked            = True
            brr.approved_by       = submitted_by
            brr.submitted_at      = datetime.utcnow()
            brr.final_approved_at = datetime.utcnow()
        else:
            brr.workflow_status = f"Pending_L{first_level.level_no}"
            brr.current_level   = first_level.level_no
            brr.locked          = True
            brr.submitted_at    = datetime.utcnow()

        create_history(
            project_code = brr.project_code,
            module_code  = _MODULE,
            record_id    = brr.id,
            level_no     = brr.current_level,
            action       = "SUBMIT",
            action_by    = submitted_by
        )

        brr.submitted_by = submitted_by
        brr.updated_by   = submitted_by
        brr.updated_at   = datetime.utcnow()

        db.session.commit()

        try:
            submitter = User.query.get(submitted_by)
            submitter_name = submitter.username if submitter else str(submitted_by)
            if first_level:
                wa.on_submit(
                    module_code="brr",
                    doc_no=brr.brr_no,
                    uuid=str(brr.id),
                    project_code=brr.project_code,
                    submitter_name=submitter_name,
                    approver_user=first_level.user,
                    current_level=first_level.level_no,
                    record_id=brr.id,
                )
        except Exception:
            pass

        return res(
            "BRR submitted",
            {"brrId": brr.id, "brrNo": brr.brr_no, "workflowStatus": brr.workflow_status},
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
# 7. APPROVE BRR
# ══════════════════════════════════════════════════════════════════

def approve_brr(brr_id, approved_by=None, comments=None):
    try:
        brr = locked(BrrMaster, brr_id)
        if not brr:
            return res("BRR not found", [], 404)

        if not brr.workflow_status.startswith("Pending"):
            return res("BRR not pending", [], 400)

        allowed = is_current_approver(brr.project_code, _MODULE, brr.current_level, approved_by)
        if not allowed:
            return res("You are not current approver", [], 403)

        gap = get_gap_level(brr.project_code, _MODULE, brr.current_level)
        if gap:
            return res(f"L{gap} is not assigned. Please assign it before approving.", [], 400)

        next_level = get_next_approver(brr.project_code, _MODULE, brr.current_level)

        if next_level:
            create_history(
                project_code = brr.project_code,
                module_code  = _MODULE,
                record_id    = brr.id,
                level_no     = brr.current_level,
                action       = "APPROVE",
                action_by    = approved_by,
                comments     = comments
            )
            brr.current_level   = next_level.level_no
            brr.workflow_status = f"Pending_L{next_level.level_no}"
        else:
            create_history(
                project_code = brr.project_code,
                module_code  = _MODULE,
                record_id    = brr.id,
                level_no     = brr.current_level,
                action       = "FINAL_APPROVE",
                action_by    = approved_by,
                comments     = comments
            )
            brr.workflow_status   = "Approved"
            brr.locked            = True
            brr.approved_by       = approved_by
            brr.final_approved_at = datetime.utcnow()

        brr.updated_by = approved_by
        brr.updated_at = datetime.utcnow()

        db.session.commit()

        try:
            approver_user = User.query.get(approved_by)
            approver_name = approver_user.username if approver_user else str(approved_by)
            if next_level:
                wa.on_approve(
                    module_code="brr",
                    doc_no=brr.brr_no,
                    uuid=str(brr.id),
                    project_code=brr.project_code,
                    approver_name=approver_name,
                    prev_level=brr.current_level,
                    next_approver_user=next_level.user,
                    next_level=next_level.level_no,
                    record_id=brr.id,
                )
            else:
                creator_user = User.query.get(brr.created_by)
                wa.on_final_approve(
                    module_code="brr",
                    doc_no=brr.brr_no,
                    uuid=str(brr.id),
                    project_code=brr.project_code,
                    approver_name=approver_name,
                    creator_user=creator_user,
                    record_id=brr.id,
                )
        except Exception:
            pass

        return res(
            "BRR approved",
            {"brrId": brr.id, "workflowStatus": brr.workflow_status, "currentLevel": brr.current_level},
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
# 8. REBACK BRR
# ══════════════════════════════════════════════════════════════════

def reback_brr(brr_id, reback_by=None, comments=None):
    try:
        brr = locked(BrrMaster, brr_id)
        if not brr:
            return res("BRR not found", [], 404)

        if not brr.workflow_status.startswith("Pending"):
            return res("BRR not pending", [], 400)

        if not comments:
            return res("Comments required", [], 400)

        allowed = is_current_approver(brr.project_code, _MODULE, brr.current_level, reback_by)
        if not allowed:
            return res("You are not current approver", [], 403)

        brr.workflow_status    = "Reback"
        brr.locked             = False
        brr.correction_sent_at = datetime.utcnow()
        brr.updated_by         = reback_by
        brr.updated_at         = datetime.utcnow()

        create_history(
            project_code = brr.project_code,
            module_code  = _MODULE,
            record_id    = brr.id,
            level_no     = brr.current_level,
            action       = "REBACK",
            action_by    = reback_by,
            comments     = comments
        )

        db.session.commit()

        try:
            reback_user = User.query.get(reback_by)
            reback_name = reback_user.username if reback_user else str(reback_by)
            creator_user = User.query.get(brr.created_by)
            wa.on_reback(
                module_code="brr",
                doc_no=brr.brr_no,
                uuid=str(brr.id),
                project_code=brr.project_code,
                approver_name=reback_name,
                creator_user=creator_user,
                comments=comments,
                record_id=brr.id,
            )
        except Exception:
            pass

        return res(
            "BRR sent for correction",
            {"brrId": brr.id, "workflowStatus": brr.workflow_status},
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
# 9. REJECT BRR
# ══════════════════════════════════════════════════════════════════

def reject_brr(brr_id, rejected_by=None, comments=None):
    try:
        brr = locked(BrrMaster, brr_id)
        if not brr:
            return res("BRR not found", [], 404)

        if not brr.workflow_status.startswith("Pending"):
            return res("BRR not pending", [], 400)

        if not comments:
            return res("Comments required", [], 400)

        allowed = is_current_approver(brr.project_code, _MODULE, brr.current_level, rejected_by)
        if not allowed:
            return res("You are not current approver", [], 403)

        brr.workflow_status = "Rejected"
        brr.locked          = True
        brr.rejected_at     = datetime.utcnow()
        brr.rejected_by     = rejected_by
        brr.status          = "Inactive"
        brr.updated_by      = rejected_by
        brr.updated_at      = datetime.utcnow()

        create_history(
            project_code = brr.project_code,
            module_code  = _MODULE,
            record_id    = brr.id,
            level_no     = brr.current_level,
            action       = "REJECT",
            action_by    = rejected_by,
            comments     = comments
        )

        db.session.commit()

        try:
            rejected_user = User.query.get(rejected_by)
            rejected_name = rejected_user.username if rejected_user else str(rejected_by)
            creator_user = User.query.get(brr.created_by)
            wa.on_reject(
                module_code="brr",
                doc_no=brr.brr_no,
                uuid=str(brr.id),
                project_code=brr.project_code,
                approver_name=rejected_name,
                creator_user=creator_user,
                comments=comments,
                record_id=brr.id,
            )
        except Exception:
            pass

        return res(
            "BRR rejected",
            {"brrId": brr.id, "workflowStatus": brr.workflow_status},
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
# 10. BRR HISTORY
# ══════════════════════════════════════════════════════════════════

def get_brr_history(brr_id):
    try:
        brr = BrrMaster.query.get(brr_id)
        if not brr:
            return res("BRR not found", [], 404)

        rows = get_history(_MODULE, brr.id)

        data = [
            {
                "id":        row.id,
                "action":    row.action,
                "level":     row.level_no,
                "comments":  row.comments,
                "actionBy":  row.user.username if row.user else None,
                "createdAt": (
                    row.created_at.strftime("%Y-%m-%d %H:%M:%S")
                    if row.created_at else None
                ),
            }
            for row in rows
        ]

        steps = get_approval_steps(
            brr.project_code,
            _MODULE,
            brr,
            rows
        )

        return res("BRR history fetched", {
            "workflowStatus": brr.workflow_status,
            "currentLevel":   brr.current_level,
            "approvalSteps":  steps,
            "history":        data,
        }, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


def get_brr_my_approval_status(brr_id, user_id):
    try:
        brr = BrrMaster.query.get(brr_id)
        if not brr:
            return res("BRR not found", [], 404)
        data = get_my_approval_status(brr.project_code, _MODULE, brr, user_id)
        return res("Approval status", data, 200)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


def delete_brr(brr_id):
    try:
        brr = locked(BrrMaster, brr_id)
        if not brr:
            return res("BRR not found", [], 404)
        if brr.locked:
            return res("Only draft BRR can be deleted", [], 400)
        db.session.delete(brr)
        db.session.commit()
        from app.modules.delete_manager.service import auto_complete_check
        auto_complete_check("BRR", brr_id)
        return res("BRR deleted successfully", [], 200)
    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)

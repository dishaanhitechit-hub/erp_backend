from app.utils.date_utils import created_ts
from decimal import Decimal
from sqlalchemy.exc import SQLAlchemyError
from app.extensions import db
from app.utils.pagination import paginate_query
from datetime import datetime
import uuid as _uuid
import json

from app.models.ogSaleOrder import OgSaleOrderMaster, OgSaleOrderItem, OgSaleOrderBoqItem
from app.models.cc_code import CCCode
from app.cloudinary_uploader import upload_file_to_bunny, delete_file_from_storage
from app.response import res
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

_MODULE = "sale_order"
MAX_TITLE = 500          # og_sale_order_master.order_title; budget and L1 keep a copy of the same size


# ══════════════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════════════

def _fmt_date(d):
    if d is None:
        return None
    if isinstance(d, datetime):
        return d.strftime("%Y-%m-%d %H:%M")
    return d.strftime("%Y-%m-%d")


def _parse_date(val):
    if not val:
        return None
    try:
        return datetime.strptime(str(val).strip(), "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def generate_erp_no():
    last = (
        db.session.query(OgSaleOrderMaster.erp_no)
        .order_by(OgSaleOrderMaster.id.desc())
        .with_for_update()
        .first()
    )
    if last:
        try:
            num = int(last[0][3:])  # strip "OSO" prefix
        except Exception:
            num = 0
    else:
        num = 0
    return f"OSO{str(num + 1).zfill(3)}"


def _upload_attachment(file, so_no, slot):
    if not file or not file.filename:
        return None
    return upload_file_to_bunny(
        file=file,
        mainFolder="og_sale_order",
        subFolder=so_no,
        fileName=slot,
    )


def _amendment_id(row, allowed):
    """A line keeps its AMD tag through an edit, but only for this order's approved amendments."""
    try:
        aid = int(row.get("amendmentId") or 0)
    except (TypeError, ValueError):
        return None
    return aid if aid and aid in allowed else None


def lines_in_sequence(og_so):
    """[(kind, line)] of the whole order in the sequence they were entered, BOQ and Non-BOQ together,
    with the ones an amendment deleted. Lines saved without a position come first: Non-BOQ, then
    BOQ, then the ones added by amendments."""
    rows = [(kind, r) for kind, lines in (("non-boq", og_so.items), ("boq", og_so.boq_items)) for r in lines]
    rows += removed_lines(og_so)
    rows.sort(key=lambda x: (x[1].position is not None, x[1].position or 0,
                             (x[1].amendment_id or 0) if x[1].position is None else 0, x[0] == "boq", x[1].sl_no))
    return rows


def removed_lines(og_so):
    """[(kind, line)] deleted by amendments."""
    return [(kind, r) for kind, model in (("non-boq", OgSaleOrderItem), ("boq", OgSaleOrderBoqItem))
            for r in model.query.filter(model.og_sale_order_id == og_so.id,
                                        model.removed_by_amendment_id.isnot(None))]


def order_serials(og_so):
    """{('non-boq'|'boq', sl_no): 1, 2, 3 …} — the line's place in the whole order. A deleted line keeps
    its number, unless another item was put in its place: then that one has it."""
    out, n = {}, 0
    for kind, r in lines_in_sequence(og_so):
        if r.removed_by_amendment_id and r.place_taken:
            out[(kind, r.sl_no)] = n + 1
            continue
        n += 1
        out[(kind, r.sl_no)] = n
    return out


def _too_long(data, items, boq_items):
    """Message for the first text longer than its column, or None. Checked before anything is saved or uploaded."""
    for key, label, size in (("orderTitle", "Order Title", MAX_TITLE), ("orderNo", "Customer Order Number", 50)):
        n = len(str(data.get(key) or "").strip())
        if n > size:
            return f"{label} is too long: {n} characters, the most is {size}"
    for kind, rows in (("Non-BOQ", items), ("BOQ", boq_items)):
        for i, r in enumerate(rows, start=1):
            for key, label, size in (("itemCode", "Item Code", 50), ("itemName", "Item Name", 2000), ("unit", "Unit", 30)):
                n = len(str(r.get(key) or ""))
                if n > size:
                    return f"{kind} item {r.get('slNo') or i}: {label} is too long: {n} characters, the most is {size}"
    return None


def _position(row):
    try:
        return int(row.get("position") or 0) or None
    except (TypeError, ValueError):
        return None


def _build_rows(raw_rows, og_sale_order_id, model_class, allowed_amendment_ids=()):
    """
    Build ORM rows from raw frontend dicts.
    All fields are manual — amount and gstAmount are computed server-side.
    Works for both OgSaleOrderItem and OgSaleOrderBoqItem.
    """
    rows        = []
    total_basic = Decimal('0')
    total_gst   = Decimal('0')

    for idx, row in enumerate(raw_rows, start=1):
        item_name = (row.get("itemName") or "").strip()
        order_qty   = Decimal(str(row.get("orderQty")   or 0))
        rate        = Decimal(str(row.get("rate")        or 0))
        if not item_name and order_qty == 0 and rate == 0:
            continue
        gst_percent = Decimal(str(row.get("gstPercent")  or 0))
        amount      = order_qty * rate
        gst_amount  = (amount * gst_percent) / 100

        rows.append(model_class(
            og_sale_order_id = og_sale_order_id,
            sl_no            = row.get("slNo") or idx,
            position         = _position(row),
            item_code        = str(row.get("itemCode") or "").strip() or None,
            item_name        = row.get("itemName"),
            item_description = row.get("itemDescription"),
            item_name_desc   = row.get("itemName"),
            unit             = row.get("unit"),
            order_qty        = order_qty,
            rate             = rate,
            amount           = amount,
            gst_percent      = gst_percent,
            gst_amount       = gst_amount,
            cc_code          = (str(row.get("ccCode") or "").strip() or None),
            amendment_id     = _amendment_id(row, allowed_amendment_ids),
        ))

        total_basic += amount
        total_gst   += gst_amount

    return rows, total_basic, total_gst


def _serialize_rows(rows):
    """Serialize OgSaleOrderItem or OgSaleOrderBoqItem rows to dicts."""
    cc_codes = list({r.cc_code for r in rows if r.cc_code})
    cc_map = {}
    if cc_codes:
        for cc in CCCode.query.filter(CCCode.cc_code.in_(cc_codes)).all():
            cc_map[cc.cc_code] = cc.cc_name
    return [
        {
            "id":              row.id,
            "slNo":            row.sl_no,
            "itemCode":        row.item_code,
            "itemName":        row.item_name,
            "itemDescription": row.item_description,
            "unit":            row.unit,
            "orderQty":        float(row.order_qty   or 0),
            "rate":            float(row.rate         or 0),
            "amount":          float(row.amount       or 0),
            "gstPercent":      float(row.gst_percent  or 0),
            "gstAmount":       float(row.gst_amount   or 0),
            "ccCode":          row.cc_code,
            "ccName":          cc_map.get(row.cc_code) if row.cc_code else None,
            "amendmentId":     row.amendment_id,
            "amendmentNo":     f"AMD-{row.amendment.amendment_seq}" if row.amendment_id and row.amendment else None,
        }
        for row in rows
    ]


def _order_lines(og_so):
    """(items, boq items) as dicts; serial = place in the whole order,
    changedBy = amendments that changed the line."""
    from .amendment import change_tags
    items, boq = _serialize_rows(og_so.items), _serialize_rows(og_so.boq_items)
    changed, serials = change_tags(og_so), order_serials(og_so)
    for kind, rows in (("non-boq", items), ("boq", boq)):
        for r in rows:
            r["changedBy"] = changed.get((kind, r["slNo"]), [])
            r["serial"] = serials[(kind, r["slNo"])]
    return items, boq


def _removed_payload(og_so):
    """Lines deleted by amendments, to show crossed out at their number."""
    rows = [(k, r) for k, r in removed_lines(og_so) if not r.place_taken]
    if not rows:
        return []
    serials = order_serials(og_so)
    return sorted(({
        "type": k, "slNo": r.sl_no, "serial": serials[(k, r.sl_no)], "itemCode": r.item_code,
        "itemName": r.item_name, "itemDescription": r.item_description, "unit": r.unit,
        "removedBy": f"AMD-{r.removed_by.amendment_seq}",
    } for k, r in rows), key=lambda x: x["serial"])


def _build_detail_payload(og_so):
    items, boq_items = _order_lines(og_so)
    return {
        "id":               og_so.id,
        "erpDocNumber":    og_so.erp_no,
        "ogSaleOrderUuid":  og_so.og_sale_order_uuid,
        "ogSaleOrderDate":  _fmt_date(og_so.og_sale_order_date),
        "orderNo":          og_so.order_no,
        "orderValidity":    _fmt_date(og_so.order_validity),
        "orderTitle":       og_so.order_title,
        "projectCode":      og_so.project_code,
        "debtorId":               og_so.debtor_id,
        "debtorName":             og_so.debtor.ledger_name      if og_so.debtor else None,
        "debtorCode":             og_so.debtor.ledger_code      if og_so.debtor else None,
        "debtorCorporateAddress": og_so.debtor.corporate_address if og_so.debtor else None,
        "basicAmount":      float(og_so.basic_amount or 0),
        "gstAmount":        float(og_so.gst_amount   or 0),
        "totalAmount":      float(og_so.total_amount  or 0),
        "attachment1":      og_so.attachment_1,
        "attachment2":      og_so.attachment_2,
        "attachment3":      og_so.attachment_3,
        "workflowStatus":   og_so.workflow_status,
        "currentLevel":     og_so.current_level,
        "locked":           og_so.locked,
        "createdBy":        og_so.creator.username   if og_so.creator   else None,
        "createdAt":        _fmt_date(og_so.created_at),
        "submittedBy":      og_so.submitter.username if og_so.submitter else None,
        "submittedAt":      _fmt_date(og_so.submitted_at),
        "approvedBy":       og_so.approver.username  if og_so.approver  else None,
        "finalApprovedAt":  _fmt_date(og_so.final_approved_at),
        "rejectedBy":       og_so.rejector.username  if og_so.rejector  else None,
        "rejectedAt":       _fmt_date(og_so.rejected_at),
        "items":            items,
        "boqItems":         boq_items,
        "removedLines":     _removed_payload(og_so),
        "amendments": [
            {"id": a.id, "label": f"AMD-{a.amendment_seq}", "amendmentNo": a.amendment_no,
             "workflowStatus": a.workflow_status, "totalAmount": float(a.total_amount or 0),
             "amendmentDate": _fmt_date(a.amendment_date)}
            for a in og_so.amendments if not a.revises_id
        ],
        "amendmentCount":   sum(1 for a in og_so.amendments if a.workflow_status == "Approved"),
    }


# ══════════════════════════════════════════════════════════════════
# 1. CREATE
# ══════════════════════════════════════════════════════════════════

def create_og_sale_order(request, user_id):
    try:
        data         = request.form
        project_code = data.get("projectCode")

        if not project_code:
            return res("projectCode required", [], 400)

        allowed = is_creator(project_code, _MODULE, user_id)
        if not allowed:
            return res("You are not an OG Sale Order creator", [], 403)

        order_title = data.get("orderTitle", "").strip()
        if not order_title:
            return res("orderTitle is required", [], 400)

        og_so_date = _parse_date(data.get("ogSaleOrderDate"))
        if not og_so_date:
            return res("ogSaleOrderDate is required (YYYY-MM-DD)", [], 400)

        try:
            items_raw = json.loads(data.get("items", "[]"))
        except Exception:
            items_raw = []

        try:
            boq_raw = json.loads(data.get("boqItems", "[]"))
        except Exception:
            boq_raw = []

        if not items_raw and not boq_raw:
            return res("At least one item or BOQ item is required", [], 400)
        too_long = _too_long(data, items_raw, boq_raw)
        if too_long:
            return res(too_long, [], 400)

        so_no   = generate_erp_no()
        so_uuid = str(_uuid.uuid4())

        att_1 = _upload_attachment(request.files.get("attachment_1"), so_no, "attachment_1")
        att_2 = _upload_attachment(request.files.get("attachment_2"), so_no, "attachment_2")
        att_3 = _upload_attachment(request.files.get("attachment_3"), so_no, "attachment_3")

        og_so = OgSaleOrderMaster(
            erp_no   = so_no,
            og_sale_order_uuid = so_uuid,
            og_sale_order_date = og_so_date,
            order_no           = data.get("orderNo") or None,
            order_validity     = _parse_date(data.get("orderValidity")),
            order_title        = order_title,
            project_code       = project_code,
            debtor_id          = data.get("debtorId") or None,
            attachment_1       = att_1,
            attachment_2       = att_2,
            attachment_3       = att_3,
            workflow_status    = "Draft",
            current_level      = 0,
            locked             = False,
            created_by         = user_id,
        )

        db.session.add(og_so)
        db.session.flush()

        built_items,     basic_items, gst_items = _build_rows(items_raw, og_so.id, OgSaleOrderItem)
        built_boq_items, basic_boq,  gst_boq   = _build_rows(boq_raw,   og_so.id, OgSaleOrderBoqItem)

        for item in built_items:
            db.session.add(item)
        for item in built_boq_items:
            db.session.add(item)

        og_so.basic_amount = basic_items + basic_boq
        og_so.gst_amount   = gst_items   + gst_boq
        og_so.total_amount = og_so.basic_amount + og_so.gst_amount

        db.session.commit()

        return res("OG Sale Order created", {
            "id":              og_so.id,
            "erpDocNumber":   og_so.erp_no,
            "ogSaleOrderUuid": og_so.og_sale_order_uuid,
        }, 201)

    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 2. LIST
# ══════════════════════════════════════════════════════════════════

def get_og_sale_order_list(data):
    try:
        project_code = data.get("projectCode")
        if not project_code:
            return res("projectCode required", [], 400)

        query = OgSaleOrderMaster.query.filter(
            OgSaleOrderMaster.project_code == project_code
        )

        if data.get("workflowStatus"):
            query = query.filter(
                OgSaleOrderMaster.workflow_status == data.get("workflowStatus")
            )
        if data.get("search"):
            term = f"%{data.get('search')}%"
            query = query.filter(
                db.or_(
                    OgSaleOrderMaster.erp_no.ilike(term),
                    OgSaleOrderMaster.order_no.ilike(term),
                    OgSaleOrderMaster.order_title.ilike(term),
                )
            )

        rows = paginate_query(query.order_by(OgSaleOrderMaster.id.desc()))[0]

        from app.models.ogSaleOrder import OgSaleOrderAmendment
        amd_count, amd_open = {}, {}
        if rows:
            for so_id, seq, st in (db.session.query(OgSaleOrderAmendment.og_sale_order_id,
                                                    OgSaleOrderAmendment.amendment_seq,
                                                    OgSaleOrderAmendment.workflow_status)
                                   .filter(OgSaleOrderAmendment.og_sale_order_id.in_([r.id for r in rows]))):
                if st == "Approved":
                    amd_count[so_id] = amd_count.get(so_id, 0) + 1
                elif st in ("Draft", "Reback") or (st or "").startswith("Pending"):
                    amd_open[so_id] = f"AMD-{seq} {st}"

        result = [
            {
                "id":              row.id,
                "erpDocNumber":   row.erp_no,
                "ogSaleOrderDate": _fmt_date(row.og_sale_order_date),
                "orderNo":         row.order_no,
                "orderValidity":   _fmt_date(row.order_validity),
                "orderTitle":      row.order_title,
                "basicAmount":     float(row.basic_amount or 0),
                "gstAmount":       float(row.gst_amount   or 0),
                "totalAmount":     float(row.total_amount  or 0),
                "workflowStatus":  row.workflow_status,
                "debtorName":             row.debtor.ledger_name      if row.debtor else None,
                "debtorCorporateAddress": row.debtor.corporate_address if row.debtor else None,
                "createdBy":       row.creator.username if row.creator else None,
                "createdAt":       _fmt_date(row.created_at),
                "createdTs":       created_ts(row.created_at),
                "amendmentCount":  amd_count.get(row.id, 0),
                "openAmendment":   amd_open.get(row.id),
            }
            for row in rows
        ]

        return res("OG Sale Order list fetched", result, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 3. DETAILS
# ══════════════════════════════════════════════════════════════════

def get_og_sale_order_details(so_id):
    try:
        og_so = OgSaleOrderMaster.query.get(so_id)
        if not og_so:
            return res("OG Sale Order not found", [], 404)
        return res("OG Sale Order details fetched", _build_detail_payload(og_so), 200)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 4. EDIT
# ══════════════════════════════════════════════════════════════════

def edit_og_sale_order(so_id, request, user_id):
    try:
        og_so = locked(OgSaleOrderMaster, so_id)
        if not og_so:
            return res("OG Sale Order not found", [], 404)

        if og_so.locked:
            return res("OG Sale Order is locked and cannot be edited", [], 400)
        if og_so.workflow_status not in ("Draft", "Reback"):
            return res("Only Draft or Reback records can be edited", [], 400)

        allowed = is_creator(og_so.project_code, _MODULE, user_id)
        if not allowed:
            return res("You are not an OG Sale Order creator", [], 403)

        data = request.form

        try:
            items_raw = json.loads(data.get("items", "[]"))
        except Exception:
            items_raw = []

        try:
            boq_raw = json.loads(data.get("boqItems", "[]"))
        except Exception:
            boq_raw = []

        if not items_raw and not boq_raw:
            return res("At least one item or BOQ item is required", [], 400)
        too_long = _too_long(data, items_raw, boq_raw)
        if too_long:
            return res(too_long, [], 400)

        # Update header fields
        if data.get("ogSaleOrderDate"):
            og_so.og_sale_order_date = _parse_date(data.get("ogSaleOrderDate"))
        if data.get("orderNo") is not None:
            og_so.order_no = data.get("orderNo") or None
        if data.get("orderValidity") is not None:
            og_so.order_validity = _parse_date(data.get("orderValidity"))
        if data.get("orderTitle"):
            og_so.order_title = data.get("orderTitle").strip()
        og_so.debtor_id = data.get("debtorId") or None

        # Upload new attachments or clear if explicitly removed
        f1 = request.files.get("attachment_1")
        f2 = request.files.get("attachment_2")
        f3 = request.files.get("attachment_3")
        if f1 and f1.filename:
            og_so.attachment_1 = _upload_attachment(f1, og_so.erp_no, "attachment_1")
        elif request.form.get("clearAttachment_1") == "true":
            delete_file_from_storage(og_so.attachment_1)
            og_so.attachment_1 = None
        if f2 and f2.filename:
            og_so.attachment_2 = _upload_attachment(f2, og_so.erp_no, "attachment_2")
        elif request.form.get("clearAttachment_2") == "true":
            delete_file_from_storage(og_so.attachment_2)
            og_so.attachment_2 = None
        if f3 and f3.filename:
            og_so.attachment_3 = _upload_attachment(f3, og_so.erp_no, "attachment_3")
        elif request.form.get("clearAttachment_3") == "true":
            delete_file_from_storage(og_so.attachment_3)
            og_so.attachment_3 = None

        # Rebuild both tables from scratch — switching between tables is handled here
        OgSaleOrderItem.query.filter_by(og_sale_order_id=og_so.id).delete()
        OgSaleOrderBoqItem.query.filter_by(og_sale_order_id=og_so.id).delete()
        db.session.flush()

        approved_amd = {a.id for a in og_so.amendments if a.workflow_status == "Approved"}
        built_items,     basic_items, gst_items = _build_rows(items_raw, og_so.id, OgSaleOrderItem, approved_amd)
        built_boq_items, basic_boq,  gst_boq   = _build_rows(boq_raw,   og_so.id, OgSaleOrderBoqItem, approved_amd)

        for item in built_items:
            db.session.add(item)
        for item in built_boq_items:
            db.session.add(item)

        og_so.basic_amount = basic_items + basic_boq
        og_so.gst_amount   = gst_items   + gst_boq
        og_so.total_amount = og_so.basic_amount + og_so.gst_amount

        if og_so.workflow_status == "Reback":
            og_so.correction_sent_at = None

        og_so.updated_by = user_id
        og_so.updated_at = datetime.utcnow()

        db.session.commit()

        return res("OG Sale Order updated", {
            "id":            og_so.id,
            "erpDocNumber": og_so.erp_no,
        }, 200)

    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 5. SUBMIT
# ══════════════════════════════════════════════════════════════════

def submit_og_sale_order(so_id, submitted_by):
    try:
        og_so = locked(OgSaleOrderMaster, so_id)
        if not og_so:
            return res("OG Sale Order not found", [], 404)
        if og_so.workflow_status not in ("Draft", "Reback"):
            return res("OG Sale Order already submitted", [], 400)
        if not og_so.items and not og_so.boq_items:
            return res("OG Sale Order has no items", [], 400)

        if og_so.workflow_status == "Reback":
            og_so.current_level = 0

        first_level = get_first_approver(og_so.project_code, _MODULE)

        if not first_level:
            og_so.workflow_status   = "Approved"
            og_so.locked            = True
            og_so.approved_by       = submitted_by
            og_so.submitted_at      = datetime.utcnow()
            og_so.final_approved_at = datetime.utcnow()
        else:
            og_so.workflow_status = f"Pending_L{first_level.level_no}"
            og_so.current_level   = first_level.level_no
            og_so.locked          = True
            og_so.submitted_at    = datetime.utcnow()

        create_history(
            project_code=og_so.project_code,
            module_code=_MODULE,
            record_id=og_so.id,
            level_no=og_so.current_level,
            action="SUBMIT",
            action_by=submitted_by,
        )

        og_so.submitted_by = submitted_by
        og_so.updated_by   = submitted_by
        og_so.updated_at   = datetime.utcnow()

        db.session.commit()

        try:
            submitter = User.query.get(submitted_by)
            submitter_name = submitter.username if submitter else str(submitted_by)
            if first_level:
                wa.on_submit(
                    module_code="og_sale_order",
                    doc_no=og_so.erp_no,
                    uuid=str(og_so.og_sale_order_uuid),
                    project_code=og_so.project_code,
                    submitter_name=submitter_name,
                    approver_user=first_level.user,
                    current_level=first_level.level_no,
                    record_id=og_so.id,
                )
        except Exception:
            pass

        return res("OG Sale Order submitted", {
            "id":             og_so.id,
            "erpDocNumber":  og_so.erp_no,
            "workflowStatus": og_so.workflow_status,
        }, 200)

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 6. APPROVE
# ══════════════════════════════════════════════════════════════════

def approve_og_sale_order(so_id, approved_by, comments=None):
    try:
        og_so = locked(OgSaleOrderMaster, so_id)
        if not og_so:
            return res("OG Sale Order not found", [], 404)
        if not og_so.workflow_status.startswith("Pending"):
            return res("OG Sale Order is not pending approval", [], 400)

        allowed = is_current_approver(
            og_so.project_code, _MODULE, og_so.current_level, approved_by
        )
        if not allowed:
            return res("You are not the current approver", [], 403)

        gap = get_gap_level(og_so.project_code, _MODULE, og_so.current_level)
        if gap:
            return res(f"L{gap} is not assigned. Please assign it before approving.", [], 400)

        next_level = get_next_approver(og_so.project_code, _MODULE, og_so.current_level)

        if next_level:
            create_history(
                project_code=og_so.project_code, module_code=_MODULE,
                record_id=og_so.id, level_no=og_so.current_level,
                action="APPROVE", action_by=approved_by, comments=comments,
            )
            og_so.current_level   = next_level.level_no
            og_so.workflow_status = f"Pending_L{next_level.level_no}"
        else:
            create_history(
                project_code=og_so.project_code, module_code=_MODULE,
                record_id=og_so.id, level_no=og_so.current_level,
                action="FINAL_APPROVE", action_by=approved_by, comments=comments,
            )
            og_so.workflow_status   = "Approved"
            og_so.locked            = True
            og_so.approved_by       = approved_by
            og_so.final_approved_at = datetime.utcnow()

        og_so.updated_by = approved_by
        og_so.updated_at = datetime.utcnow()

        db.session.commit()

        try:
            approver_user = User.query.get(approved_by)
            approver_name = approver_user.username if approver_user else str(approved_by)
            if next_level:
                wa.on_approve(
                    module_code="og_sale_order",
                    doc_no=og_so.erp_no,
                    uuid=str(og_so.og_sale_order_uuid),
                    project_code=og_so.project_code,
                    approver_name=approver_name,
                    prev_level=og_so.current_level,
                    next_approver_user=next_level.user,
                    next_level=next_level.level_no,
                    record_id=og_so.id,
                )
            else:
                creator_user = User.query.get(og_so.created_by)
                wa.on_final_approve(
                    module_code="og_sale_order",
                    doc_no=og_so.erp_no,
                    uuid=str(og_so.og_sale_order_uuid),
                    project_code=og_so.project_code,
                    approver_name=approver_name,
                    creator_user=creator_user,
                    record_id=og_so.id,
                )
        except Exception:
            pass

        return res("OG Sale Order approved", {
            "id":             og_so.id,
            "workflowStatus": og_so.workflow_status,
            "currentLevel":   og_so.current_level,
        }, 200)

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 7. REBACK
# ══════════════════════════════════════════════════════════════════

def reback_og_sale_order(so_id, reback_by, comments=None):
    try:
        og_so = locked(OgSaleOrderMaster, so_id)
        if not og_so:
            return res("OG Sale Order not found", [], 404)
        if not og_so.workflow_status.startswith("Pending"):
            return res("OG Sale Order is not pending", [], 400)
        if not comments:
            return res("Comments required for reback", [], 400)

        allowed = is_current_approver(
            og_so.project_code, _MODULE, og_so.current_level, reback_by
        )
        if not allowed:
            return res("You are not the current approver", [], 403)

        og_so.workflow_status    = "Reback"
        og_so.locked             = False
        og_so.correction_sent_at = datetime.utcnow()
        og_so.updated_by         = reback_by
        og_so.updated_at         = datetime.utcnow()

        create_history(
            project_code=og_so.project_code, module_code=_MODULE,
            record_id=og_so.id, level_no=og_so.current_level,
            action="REBACK", action_by=reback_by, comments=comments,
        )

        db.session.commit()

        try:
            reback_user = User.query.get(reback_by)
            reback_name = reback_user.username if reback_user else str(reback_by)
            creator_user = User.query.get(og_so.created_by)
            wa.on_reback(
                module_code="og_sale_order",
                doc_no=og_so.erp_no,
                uuid=str(og_so.og_sale_order_uuid),
                project_code=og_so.project_code,
                approver_name=reback_name,
                creator_user=creator_user,
                comments=comments,
                record_id=og_so.id,
            )
        except Exception:
            pass

        return res("OG Sale Order sent for correction", {
            "id":             og_so.id,
            "workflowStatus": og_so.workflow_status,
        }, 200)

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 8. REJECT
# ══════════════════════════════════════════════════════════════════

def reject_og_sale_order(so_id, rejected_by, comments=None):
    try:
        og_so = locked(OgSaleOrderMaster, so_id)
        if not og_so:
            return res("OG Sale Order not found", [], 404)
        if not og_so.workflow_status.startswith("Pending"):
            return res("OG Sale Order is not pending", [], 400)
        if not comments:
            return res("Comments required for rejection", [], 400)

        allowed = is_current_approver(
            og_so.project_code, _MODULE, og_so.current_level, rejected_by
        )
        if not allowed:
            return res("You are not the current approver", [], 403)

        og_so.workflow_status = "Rejected"
        og_so.locked          = True
        og_so.rejected_at     = datetime.utcnow()
        og_so.rejected_by     = rejected_by
        og_so.status          = "Inactive"
        og_so.updated_by      = rejected_by
        og_so.updated_at      = datetime.utcnow()

        create_history(
            project_code=og_so.project_code, module_code=_MODULE,
            record_id=og_so.id, level_no=og_so.current_level,
            action="REJECT", action_by=rejected_by, comments=comments,
        )

        db.session.commit()

        try:
            rejected_user = User.query.get(rejected_by)
            rejected_name = rejected_user.username if rejected_user else str(rejected_by)
            creator_user = User.query.get(og_so.created_by)
            wa.on_reject(
                module_code="og_sale_order",
                doc_no=og_so.erp_no,
                uuid=str(og_so.og_sale_order_uuid),
                project_code=og_so.project_code,
                approver_name=rejected_name,
                creator_user=creator_user,
                comments=comments,
                record_id=og_so.id,
            )
        except Exception:
            pass

        return res("OG Sale Order rejected", {
            "id":             og_so.id,
            "workflowStatus": og_so.workflow_status,
        }, 200)

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 9. HISTORY
# ══════════════════════════════════════════════════════════════════

def get_og_sale_order_history(so_id):
    try:
        og_so = OgSaleOrderMaster.query.get(so_id)
        if not og_so:
            return res("OG Sale Order not found", [], 404)

        rows = get_history(_MODULE, og_so.id)

        history = [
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

        steps = get_approval_steps(og_so.project_code, _MODULE, og_so, rows)

        return res("History fetched", {
            "workflowStatus": og_so.workflow_status,
            "currentLevel":   og_so.current_level,
            "approvalSteps":  steps,
            "history":        history,
        }, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 10. MY APPROVAL STATUS
# ══════════════════════════════════════════════════════════════════

def get_og_sale_order_my_approval_status(so_id, user_id):
    try:
        og_so = OgSaleOrderMaster.query.get(so_id)
        if not og_so:
            return res("OG Sale Order not found", [], 404)
        data = get_my_approval_status(og_so.project_code, _MODULE, og_so, user_id)
        return res("Approval status", data, 200)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 11. GET BY UUID  (public — no JWT)
# ══════════════════════════════════════════════════════════════════

def get_og_sale_order_by_uuid(so_uuid):
    try:
        og_so = OgSaleOrderMaster.query.filter_by(og_sale_order_uuid=so_uuid).first()
        if not og_so:
            return res("OG Sale Order not found", [], 404)
        return res("OG Sale Order details fetched", _build_detail_payload(og_so), 200)
    except Exception as e:
        return res(str(e), [], 500)


def delete_og_sale_order(order_id):
    try:
        order = locked(OgSaleOrderMaster, order_id)
        if not order:
            return res("OG Sale Order not found", [], 404)
        if order.locked:
            return res("Only draft OG Sale Order can be deleted", [], 400)
        OgSaleOrderBoqItem.query.filter_by(og_sale_order_id=order.id).delete()
        OgSaleOrderItem.query.filter_by(og_sale_order_id=order.id).delete()
        db.session.delete(order)
        db.session.commit()
        from app.modules.delete_manager.service import auto_complete_check
        auto_complete_check("OG_SALE_ORDER", order_id)
        return res("OG Sale Order deleted successfully", [], 200)
    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def _trade_receivables_sg():
    """Id of the Trade Receivables sub-group, by its name (81 is its id in the
    database this was first written for)."""
    from app.models.category_group import SubGroupMaster
    row = (SubGroupMaster.query.filter(SubGroupMaster.sub_group_name.ilike("trade receivable%"))
           .order_by(SubGroupMaster.id).first())
    return row.id if row else 81


def get_revenue_cc_list():
    """Return CC codes from the Trade Receivables BS sub-group (sale revenue CCs)."""
    try:
        ccs = (
            CCCode.query
            .filter(CCCode.sub_group_id == _trade_receivables_sg())
            .filter(CCCode.pl_linked == True)
            .order_by(CCCode.cc_code)
            .all()
        )
        result = [
            {
                "ccCode": cc.cc_code,
                "ccName": cc.cc_name,
                "id": cc.id,
            }
            for cc in ccs
        ]
        return res("Revenue CC list fetched", result, 200)
    except Exception as e:
        return res(str(e), [], 500)

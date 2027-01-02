from app.utils.date_utils import created_ts, fmt_time
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload
from app.extensions import db
from app.utils.pagination import paginate_query
from datetime import datetime
import uuid as _uuid

from app.models.debitNote import DebitNoteMaster, DebitNoteItem, DebitNoteGst
from app.models.purchaseBill import PurchaseBillMaster
from app.models.vendor import Vendor as VendorModel
from app.cloudinary_uploader import delete_file_from_storage
from app.response import res
from app.modules.finance.invoices.note_files import NoteFile
from app.modules.finance.invoices.note_numbers import save_error, set_number
from app.modules.finance.invoices.notes import check_note, fill_note, invoice_payload, item_payload
from app.utils.row_lock import locked
from app.utils.date_utils import parse_date, fmt_date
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

_MODULE = "debit_note"
KIND = "purchase"          # the invoice it is made on: rules in finance/invoices/notes.py




def _build_dn_payload(dn):
    vendor, invoice = dn.vendor, invoice_payload(KIND, dn)
    return {
        "id":              dn.id,
        "debitNoteNo":     dn.debit_note_no,
        "debitNoteUuid":   dn.debit_note_uuid,
        "entryDate":       fmt_date(dn.entry_date),
        "projectCode":     dn.project_code,
        "vendorId":        dn.vendor_id,
        "vendorName":      vendor.ledger_name if vendor else None,
        "vendorGstn":      vendor.gstin       if vendor else None,
        **invoice,
        "purchaseBillId":  dn.purchase_bill_id,
        "purchaseBillNo":  invoice["invoiceNo"],
        "creditNoteNo":    dn.credit_note_no,
        "creditNoteDate":  fmt_date(dn.credit_note_date),
        "basicAmount":     float(dn.basic_amount or 0),
        "gstAmount":       float(dn.gst_amount   or 0),
        "totalAmount":     float(dn.total_amount  or 0),
        "remarks":         dn.remarks,
        "workflowStatus":  dn.workflow_status,
        "currentLevel":    dn.current_level,
        "locked":          dn.locked,
        "createdBy":       dn.creator.username   if dn.creator   else None,
        "createdAt":       fmt_time(dn.created_at),
        "submittedBy":     dn.submitter.username if dn.submitter else None,
        "submittedAt":     fmt_time(dn.submitted_at),
        "approvedBy":      dn.approver.username  if dn.approver  else None,
        "finalApprovedAt": fmt_time(dn.final_approved_at),
        "rejectedBy":      dn.rejector.username  if dn.rejector  else None,
        "rejectedAt":      fmt_time(dn.rejected_at),
        "items":           [item_payload(i) for i in dn.items],
        "gstLines": [
            {
                "id":         g.id,
                "gstType":    g.gst_type,
                "ccCode":     g.cc_code,
                "ccName":     g.cc_name,
                "percent":    float(g.percent    or 0),
                "gstAmount":  float(g.gst_amount or 0),
                "isSelected": g.is_selected,
            }
            for g in dn.gst_lines
        ],
    }


# ══════════════════════════════════════════════════════════════════
# 1. CREATE
# ══════════════════════════════════════════════════════════════════

def create_debit_note(data, user_id, file=None):
    stored = NoteFile()
    try:
        project_code = (data.get("projectCode") or "").strip()
        if not project_code:
            return res("projectCode required", [], 400)

        allowed = is_creator(project_code, _MODULE, user_id)
        if not allowed:
            return res("You are not authorized to create debit notes", [], 403)

        dn = DebitNoteMaster(
            debit_note_uuid = str(_uuid.uuid4()),
            project_code     = project_code,
            credit_note_no   = data.get("creditNoteNo"),
            credit_note_date = parse_date(data.get("creditNoteDate")),
            remarks          = data.get("remarks"),
            workflow_status  = "Draft",
            current_level    = 0,
            locked           = False,
            created_by       = user_id,
        )
        set_number(KIND, dn, data.get("noteNumber"))
        fill_note(KIND, dn, data)
        stored.put(KIND, dn.debit_note_uuid or str(dn.id), dn, file, data.get("clearAttachment"))

        db.session.commit()
        stored.done()

        return res("Debit note created", {
            "id":            dn.id,
            "debitNoteNo":   dn.debit_note_no,
            "debitNoteUuid": dn.debit_note_uuid,
            "attachment":    dn.attachment,
        }, 201)

    except Exception as e:
        db.session.rollback()
        stored.undo()
        message, code = save_error(KIND, e)
        return res(message, [], code)


# ══════════════════════════════════════════════════════════════════
# 2. LIST
# ══════════════════════════════════════════════════════════════════

def get_debit_note_list(data):
    try:
        project_code = data.get("projectCode")
        if not project_code:
            return res("projectCode required", [], 400)

        query = (
            DebitNoteMaster.query
            .filter(DebitNoteMaster.project_code == project_code)
            .options(joinedload(DebitNoteMaster.purchase_bill), joinedload(DebitNoteMaster.vendor))
        )

        if data.get("workflowStatus"):
            query = query.filter(DebitNoteMaster.workflow_status == data.get("workflowStatus"))
        if data.get("search"):
            term  = f"%{data.get('search')}%"
            query = query.join(DebitNoteMaster.vendor, isouter=True).filter(
                db.or_(
                    DebitNoteMaster.debit_note_no.ilike(term),
                    DebitNoteMaster.purchase_bill.has(db.or_(PurchaseBillMaster.purchase_bill_no.ilike(term),
                                                             PurchaseBillMaster.vendor_bill_no.ilike(term))),
                    VendorModel.ledger_name.ilike(term),
                )
            )

        rows = paginate_query(query.order_by(DebitNoteMaster.id.desc()))[0]

        result = [
            {
                "id":             r.id,
                "debitNoteNo":    r.debit_note_no,
                "entryDate":      fmt_date(r.entry_date),
                "purchaseBillNo": r.purchase_bill.purchase_bill_no if r.purchase_bill else None,
                "billNumber":     r.purchase_bill.vendor_bill_no   if r.purchase_bill else None,
                "vendorName":     r.vendor.ledger_name if r.vendor else None,
                "basicAmount":    float(r.basic_amount or 0),
                "gstAmount":      float(r.gst_amount   or 0),
                "totalAmount":    float(r.total_amount  or 0),
                "workflowStatus": r.workflow_status,
                "createdBy":      r.creator.username if r.creator else None,
                "createdAt":      fmt_time(r.created_at),
                "createdTs":      created_ts(r.created_at),
            }
            for r in rows
        ]

        return res("Debit note list fetched", result, 200)

    except Exception as e:
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)


# ══════════════════════════════════════════════════════════════════
# 3. DETAILS
# ══════════════════════════════════════════════════════════════════

def get_debit_note_details(dn_id):
    try:
        dn = DebitNoteMaster.query.get(dn_id)
        if not dn:
            return res("Debit note not found", [], 404)
        return res("Debit note details fetched", {**_build_dn_payload(dn), "attachment": dn.attachment}, 200)
    except Exception as e:
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)


# ══════════════════════════════════════════════════════════════════
# 4. EDIT
# ══════════════════════════════════════════════════════════════════

def edit_debit_note(dn_id, data, user_id, file=None):
    stored = NoteFile()
    try:
        dn = locked(DebitNoteMaster, dn_id)
        if not dn:
            return res("Debit note not found", [], 404)
        if dn.locked:
            return res("Debit note is locked and cannot be edited", [], 400)
        if dn.workflow_status not in ("Draft", "Reback"):
            return res("Only Draft or Reback records can be edited", [], 400)

        allowed = is_creator(dn.project_code, _MODULE, user_id)
        if not allowed:
            return res("You are not authorized to edit this debit note", [], 403)

        if data.get("creditNoteNo") is not None:
            dn.credit_note_no = data["creditNoteNo"] or None
        if data.get("creditNoteDate") is not None:
            dn.credit_note_date = parse_date(data["creditNoteDate"])
        set_number(KIND, dn, data.get("noteNumber"))
        fill_note(KIND, dn, data)
        stored.put(KIND, dn.debit_note_uuid or str(dn.id), dn, file, data.get("clearAttachment"))

        if dn.workflow_status == "Reback":
            dn.correction_sent_at = None

        dn.updated_by = user_id
        dn.updated_at = datetime.utcnow()

        db.session.commit()
        stored.done()
        return res("Debit note updated", {"id": dn.id, "debitNoteNo": dn.debit_note_no, "attachment": dn.attachment}, 200)

    except Exception as e:
        db.session.rollback()
        stored.undo()
        message, code = save_error(KIND, e)
        return res(message, [], code)


# ══════════════════════════════════════════════════════════════════
# 5. SUBMIT
# ══════════════════════════════════════════════════════════════════

def submit_debit_note(dn_id, user_id):
    try:
        dn = locked(DebitNoteMaster, dn_id)
        if not dn:
            return res("Debit note not found", [], 404)
        if dn.workflow_status not in ("Draft", "Reback"):
            return res("Debit note already submitted", [], 400)
        if not dn.items:
            return res("Debit note has no items", [], 400)
        check_note(KIND, dn)

        if dn.workflow_status == "Reback":
            dn.current_level = 0

        first_level = get_first_approver(dn.project_code, _MODULE)

        if not first_level:
            dn.workflow_status   = "Approved"
            dn.locked            = True
            dn.approved_by       = user_id
            dn.submitted_at      = datetime.utcnow()
            dn.final_approved_at = datetime.utcnow()
        else:
            dn.workflow_status = f"Pending_L{first_level.level_no}"
            dn.current_level   = first_level.level_no
            dn.locked          = True
            dn.submitted_at    = datetime.utcnow()

        create_history(
            project_code = dn.project_code,
            module_code  = _MODULE,
            record_id    = dn.id,
            level_no     = dn.current_level,
            action       = "SUBMIT",
            action_by    = user_id,
        )

        dn.submitted_by = user_id
        dn.updated_by   = user_id
        dn.updated_at   = datetime.utcnow()

        if dn.workflow_status == "Approved":
            db.session.flush()
            from app.modules.finance.accounting import post_or_error
            err = post_or_error("debit_note", dn.id, user_id)
            if err:
                db.session.rollback()
                return res(err, [], 400)

        db.session.commit()
        return res("Debit note submitted", {"id": dn.id, "workflowStatus": dn.workflow_status}, 200)

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)


# ══════════════════════════════════════════════════════════════════
# 6. APPROVE
# ══════════════════════════════════════════════════════════════════

def approve_debit_note(dn_id, approved_by, comments=None):
    try:
        dn = locked(DebitNoteMaster, dn_id)
        if not dn:
            return res("Debit note not found", [], 404)
        if not dn.workflow_status.startswith("Pending"):
            return res("Debit note is not pending approval", [], 400)

        allowed = is_current_approver(dn.project_code, _MODULE, dn.current_level, approved_by)
        if not allowed:
            return res("You are not the current approver", [], 403)

        gap = get_gap_level(dn.project_code, _MODULE, dn.current_level)
        if gap:
            return res(f"L{gap} is not assigned. Please assign it before approving.", [], 400)

        next_level = get_next_approver(dn.project_code, _MODULE, dn.current_level)

        if next_level:
            create_history(
                project_code=dn.project_code, module_code=_MODULE,
                record_id=dn.id, level_no=dn.current_level,
                action="APPROVE", action_by=approved_by, comments=comments,
            )
            dn.current_level   = next_level.level_no
            dn.workflow_status = f"Pending_L{next_level.level_no}"
        else:
            create_history(
                project_code=dn.project_code, module_code=_MODULE,
                record_id=dn.id, level_no=dn.current_level,
                action="FINAL_APPROVE", action_by=approved_by, comments=comments,
            )
            dn.workflow_status   = "Approved"
            dn.locked            = True
            dn.approved_by       = approved_by
            dn.final_approved_at = datetime.utcnow()
            check_note(KIND, dn)

        dn.updated_by = approved_by
        dn.updated_at = datetime.utcnow()

        if dn.workflow_status == "Approved":
            db.session.flush()
            from app.modules.finance.accounting import post_or_error
            err = post_or_error("debit_note", dn.id, approved_by)
            if err:
                db.session.rollback()
                return res(err, [], 400)

        db.session.commit()

        return res("Debit note approved", {"id": dn.id, "workflowStatus": dn.workflow_status}, 200)

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)


# ══════════════════════════════════════════════════════════════════
# 7. REBACK
# ══════════════════════════════════════════════════════════════════

def reback_debit_note(dn_id, reback_by, comments=None):
    try:
        dn = locked(DebitNoteMaster, dn_id)
        if not dn:
            return res("Debit note not found", [], 404)
        if not dn.workflow_status.startswith("Pending"):
            return res("Debit note is not pending", [], 400)
        if not comments:
            return res("Comments required for reback", [], 400)

        allowed = is_current_approver(dn.project_code, _MODULE, dn.current_level, reback_by)
        if not allowed:
            return res("You are not the current approver", [], 403)

        dn.workflow_status    = "Reback"
        dn.locked             = False
        dn.correction_sent_at = datetime.utcnow()
        dn.updated_by         = reback_by
        dn.updated_at         = datetime.utcnow()

        create_history(
            project_code=dn.project_code, module_code=_MODULE,
            record_id=dn.id, level_no=dn.current_level,
            action="REBACK", action_by=reback_by, comments=comments,
        )

        db.session.commit()
        return res("Debit note sent for correction", {"id": dn.id, "workflowStatus": dn.workflow_status}, 200)

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)


# ══════════════════════════════════════════════════════════════════
# 8. REJECT
# ══════════════════════════════════════════════════════════════════

def reject_debit_note(dn_id, rejected_by, comments=None):
    try:
        dn = locked(DebitNoteMaster, dn_id)
        if not dn:
            return res("Debit note not found", [], 404)
        if not dn.workflow_status.startswith("Pending"):
            return res("Debit note is not pending", [], 400)
        if not comments:
            return res("Comments required for rejection", [], 400)

        allowed = is_current_approver(dn.project_code, _MODULE, dn.current_level, rejected_by)
        if not allowed:
            return res("You are not the current approver", [], 403)

        dn.workflow_status = "Rejected"
        dn.locked          = True
        dn.rejected_at     = datetime.utcnow()
        dn.rejected_by     = rejected_by
        dn.status          = "Inactive"
        dn.updated_by      = rejected_by
        dn.updated_at      = datetime.utcnow()

        create_history(
            project_code=dn.project_code, module_code=_MODULE,
            record_id=dn.id, level_no=dn.current_level,
            action="REJECT", action_by=rejected_by, comments=comments,
        )

        db.session.commit()
        return res("Debit note rejected", {"id": dn.id, "workflowStatus": dn.workflow_status}, 200)

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)


# ══════════════════════════════════════════════════════════════════
# 9. HISTORY
# ══════════════════════════════════════════════════════════════════

def get_debit_note_history(dn_id):
    try:
        dn = DebitNoteMaster.query.get(dn_id)
        if not dn:
            return res("Debit note not found", [], 404)

        rows = get_history(_MODULE, dn.id)

        history = [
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

        steps = get_approval_steps(dn.project_code, _MODULE, dn, rows)

        return res("History fetched", {
            "workflowStatus": dn.workflow_status,
            "currentLevel":   dn.current_level,
            "approvalSteps":  steps,
            "history":        history,
        }, 200)

    except Exception as e:
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)


# ══════════════════════════════════════════════════════════════════
# 10. MY APPROVAL STATUS
# ══════════════════════════════════════════════════════════════════

def get_dn_my_approval_status(dn_id, user_id):
    try:
        dn = DebitNoteMaster.query.get(dn_id)
        if not dn:
            return res("Debit note not found", [], 404)
        data = get_my_approval_status(dn.project_code, _MODULE, dn, user_id)
        return res("Approval status", data, 200)
    except Exception as e:
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)


# ══════════════════════════════════════════════════════════════════
# 11. UUID LOOKUP
# ══════════════════════════════════════════════════════════════════

def get_debit_note_by_uuid(dn_uuid):
    try:
        dn = DebitNoteMaster.query.filter_by(debit_note_uuid=dn_uuid).first()
        if not dn:
            return res("Debit note not found", [], 404)
        return res("Debit note details fetched", _build_dn_payload(dn), 200)
    except Exception as e:
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)


def delete_debit_note(dn_id):
    try:
        dn = locked(DebitNoteMaster, dn_id)
        if not dn:
            return res("Debit Note not found", [], 404)
        if dn.locked:
            return res("Only draft Debit Note can be deleted", [], 400)
        from app.modules.finance.accounting.deletion_guard import check_posted_before_delete
        can_delete, msg = check_posted_before_delete("DebitNoteMaster", dn_id)
        if not can_delete:
            return res(msg, [], 400)
        DebitNoteGst.query.filter_by(debit_note_id=dn.id).delete()
        DebitNoteItem.query.filter_by(debit_note_id=dn.id).delete()
        saved = dn.attachment
        db.session.delete(dn)
        db.session.commit()
        delete_file_from_storage(saved)
        from app.modules.delete_manager.service import auto_complete_check
        auto_complete_check("DEBIT_NOTE", dn_id)
        return res("Debit Note deleted successfully", [], 200)
    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)

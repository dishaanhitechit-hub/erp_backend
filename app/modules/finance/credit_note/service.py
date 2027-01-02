from app.utils.date_utils import created_ts, fmt_time
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload
from app.extensions import db
from app.utils.pagination import paginate_query
from datetime import datetime
import uuid as _uuid

from app.models.creditNote import CreditNoteMaster, CreditNoteItem, CreditNoteGst
from app.models.saleBill import SaleBillMaster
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

_MODULE = "credit_note"
KIND = "sale"          # the invoice it is made on: rules in finance/invoices/notes.py




def _build_cn_payload(cn):
    vendor, invoice = cn.vendor, invoice_payload(KIND, cn)
    return {
        "id":              cn.id,
        "creditNoteNo":     cn.credit_note_no,
        "creditNoteUuid":   cn.credit_note_uuid,
        "entryDate":       fmt_date(cn.entry_date),
        "projectCode":     cn.project_code,
        "vendorId":        cn.vendor_id,
        "vendorName":      vendor.ledger_name if vendor else None,
        "vendorGstn":      vendor.gstin       if vendor else None,
        **invoice,
        "saleBillId":      cn.sale_bill_id,
        "saleBillNo":      invoice["invoiceNo"],
        "debitNoteNo":    cn.debit_note_no,
        "debitNoteDate":  fmt_date(cn.debit_note_date),
        "basicAmount":     float(cn.basic_amount or 0),
        "gstAmount":       float(cn.gst_amount   or 0),
        "totalAmount":     float(cn.total_amount  or 0),
        "remarks":         cn.remarks,
        "workflowStatus":  cn.workflow_status,
        "currentLevel":    cn.current_level,
        "locked":          cn.locked,
        "createdBy":       cn.creator.username   if cn.creator   else None,
        "createdAt":       fmt_time(cn.created_at),
        "submittedBy":     cn.submitter.username if cn.submitter else None,
        "submittedAt":     fmt_time(cn.submitted_at),
        "approvedBy":      cn.approver.username  if cn.approver  else None,
        "finalApprovedAt": fmt_time(cn.final_approved_at),
        "rejectedBy":      cn.rejector.username  if cn.rejector  else None,
        "rejectedAt":      fmt_time(cn.rejected_at),
        "items":           [item_payload(i) for i in cn.items],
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
            for g in cn.gst_lines
        ],
    }


# ══════════════════════════════════════════════════════════════════
# 1. CREATE
# ══════════════════════════════════════════════════════════════════

def create_credit_note(data, user_id, file=None):
    stored = NoteFile()
    try:
        project_code = (data.get("projectCode") or "").strip()
        if not project_code:
            return res("projectCode required", [], 400)

        allowed = is_creator(project_code, _MODULE, user_id)
        if not allowed:
            return res("You are not authorized to create credit notes", [], 403)

        cn = CreditNoteMaster(
            credit_note_uuid = str(_uuid.uuid4()),
            project_code     = project_code,
            debit_note_no   = data.get("debitNoteNo"),
            debit_note_date = parse_date(data.get("debitNoteDate")),
            remarks          = data.get("remarks"),
            workflow_status  = "Draft",
            current_level    = 0,
            locked           = False,
            created_by       = user_id,
        )
        set_number(KIND, cn, data.get("noteNumber"))
        fill_note(KIND, cn, data)
        stored.put(KIND, cn.credit_note_uuid or str(cn.id), cn, file, data.get("clearAttachment"))

        db.session.commit()
        stored.done()

        return res("Credit note created", {
            "id":             cn.id,
            "creditNoteNo":   cn.credit_note_no,
            "creditNoteUuid": cn.credit_note_uuid,
            "attachment":    cn.attachment,
        }, 201)

    except Exception as e:
        db.session.rollback()
        stored.undo()
        message, code = save_error(KIND, e)
        return res(message, [], code)


# ══════════════════════════════════════════════════════════════════
# 2. LIST
# ══════════════════════════════════════════════════════════════════

def get_credit_note_list(data):
    try:
        project_code = data.get("projectCode")
        if not project_code:
            return res("projectCode required", [], 400)

        query = (
            CreditNoteMaster.query
            .filter(CreditNoteMaster.project_code == project_code)
            .options(joinedload(CreditNoteMaster.sale_bill), joinedload(CreditNoteMaster.vendor))
        )

        if data.get("workflowStatus"):
            query = query.filter(CreditNoteMaster.workflow_status == data.get("workflowStatus"))
        if data.get("search"):
            term  = f"%{data.get('search')}%"
            query = query.join(CreditNoteMaster.vendor, isouter=True).filter(
                db.or_(
                    CreditNoteMaster.credit_note_no.ilike(term),
                    CreditNoteMaster.sale_bill.has(SaleBillMaster.sale_bill_no.ilike(term)),
                    VendorModel.ledger_name.ilike(term),
                )
            )

        rows = paginate_query(query.order_by(CreditNoteMaster.id.desc()))[0]

        result = [
            {
                "id":             r.id,
                "creditNoteNo":   r.credit_note_no,
                "entryDate":      fmt_date(r.entry_date),
                "saleBillNo":     r.sale_bill.sale_bill_no  if r.sale_bill else None,
                "vendorName":     r.vendor.ledger_name      if r.vendor    else None,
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

        return res("Credit note list fetched", result, 200)

    except Exception as e:
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)


# ══════════════════════════════════════════════════════════════════
# 3. DETAILS
# ══════════════════════════════════════════════════════════════════

def get_credit_note_details(cn_id):
    try:
        cn = CreditNoteMaster.query.get(cn_id)
        if not cn:
            return res("Credit note not found", [], 404)
        return res("Credit note details fetched", {**_build_cn_payload(cn), "attachment": cn.attachment}, 200)
    except Exception as e:
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)


# ══════════════════════════════════════════════════════════════════
# 4. EDIT
# ══════════════════════════════════════════════════════════════════

def edit_credit_note(cn_id, data, user_id, file=None):
    stored = NoteFile()
    try:
        cn = locked(CreditNoteMaster, cn_id)
        if not cn:
            return res("Credit note not found", [], 404)
        if cn.locked:
            return res("Credit note is locked and cannot be edited", [], 400)
        if cn.workflow_status not in ("Draft", "Reback"):
            return res("Only Draft or Reback records can be edited", [], 400)

        allowed = is_creator(cn.project_code, _MODULE, user_id)
        if not allowed:
            return res("You are not authorized to edit this credit note", [], 403)

        if data.get("debitNoteNo") is not None:
            cn.debit_note_no = data["debitNoteNo"] or None
        if data.get("debitNoteDate") is not None:
            cn.debit_note_date = parse_date(data["debitNoteDate"])
        set_number(KIND, cn, data.get("noteNumber"))
        fill_note(KIND, cn, data)
        stored.put(KIND, cn.credit_note_uuid or str(cn.id), cn, file, data.get("clearAttachment"))

        if cn.workflow_status == "Reback":
            cn.correction_sent_at = None

        cn.updated_by = user_id
        cn.updated_at = datetime.utcnow()

        db.session.commit()
        stored.done()
        return res("Credit note updated", {"id": cn.id, "creditNoteNo": cn.credit_note_no, "attachment": cn.attachment}, 200)

    except Exception as e:
        db.session.rollback()
        stored.undo()
        message, code = save_error(KIND, e)
        return res(message, [], code)


# ══════════════════════════════════════════════════════════════════
# 5. SUBMIT
# ══════════════════════════════════════════════════════════════════

def submit_credit_note(cn_id, user_id):
    try:
        cn = locked(CreditNoteMaster, cn_id)
        if not cn:
            return res("Credit note not found", [], 404)
        if cn.workflow_status not in ("Draft", "Reback"):
            return res("Credit note already submitted", [], 400)
        if not cn.items:
            return res("Credit note has no items", [], 400)
        check_note(KIND, cn)

        if cn.workflow_status == "Reback":
            cn.current_level = 0

        first_level = get_first_approver(cn.project_code, _MODULE)

        if not first_level:
            cn.workflow_status   = "Approved"
            cn.locked            = True
            cn.approved_by       = user_id
            cn.submitted_at      = datetime.utcnow()
            cn.final_approved_at = datetime.utcnow()
        else:
            cn.workflow_status = f"Pending_L{first_level.level_no}"
            cn.current_level   = first_level.level_no
            cn.locked          = True
            cn.submitted_at    = datetime.utcnow()

        create_history(
            project_code = cn.project_code,
            module_code  = _MODULE,
            record_id    = cn.id,
            level_no     = cn.current_level,
            action       = "SUBMIT",
            action_by    = user_id,
        )

        cn.submitted_by = user_id
        cn.updated_by   = user_id
        cn.updated_at   = datetime.utcnow()

        if cn.workflow_status == "Approved":
            db.session.flush()
            from app.modules.finance.accounting import post_or_error
            err = post_or_error("credit_note", cn.id, user_id)
            if err:
                db.session.rollback()
                return res(err, [], 400)

        db.session.commit()
        return res("Credit note submitted", {"id": cn.id, "workflowStatus": cn.workflow_status}, 200)

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)


# ══════════════════════════════════════════════════════════════════
# 6. APPROVE
# ══════════════════════════════════════════════════════════════════

def approve_credit_note(cn_id, approved_by, comments=None):
    try:
        cn = locked(CreditNoteMaster, cn_id)
        if not cn:
            return res("Credit note not found", [], 404)
        if not cn.workflow_status.startswith("Pending"):
            return res("Credit note is not pending approval", [], 400)

        allowed = is_current_approver(cn.project_code, _MODULE, cn.current_level, approved_by)
        if not allowed:
            return res("You are not the current approver", [], 403)

        gap = get_gap_level(cn.project_code, _MODULE, cn.current_level)
        if gap:
            return res(f"L{gap} is not assigned. Please assign it before approving.", [], 400)

        next_level = get_next_approver(cn.project_code, _MODULE, cn.current_level)

        if next_level:
            create_history(
                project_code=cn.project_code, module_code=_MODULE,
                record_id=cn.id, level_no=cn.current_level,
                action="APPROVE", action_by=approved_by, comments=comments,
            )
            cn.current_level   = next_level.level_no
            cn.workflow_status = f"Pending_L{next_level.level_no}"
        else:
            create_history(
                project_code=cn.project_code, module_code=_MODULE,
                record_id=cn.id, level_no=cn.current_level,
                action="FINAL_APPROVE", action_by=approved_by, comments=comments,
            )
            cn.workflow_status   = "Approved"
            cn.locked            = True
            cn.approved_by       = approved_by
            cn.final_approved_at = datetime.utcnow()
            check_note(KIND, cn)

        cn.updated_by = approved_by
        cn.updated_at = datetime.utcnow()

        if cn.workflow_status == "Approved":
            db.session.flush()
            from app.modules.finance.accounting import post_or_error
            err = post_or_error("credit_note", cn.id, approved_by)
            if err:
                db.session.rollback()
                return res(err, [], 400)

        db.session.commit()

        return res("Credit note approved", {"id": cn.id, "workflowStatus": cn.workflow_status}, 200)

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)


# ══════════════════════════════════════════════════════════════════
# 7. REBACK
# ══════════════════════════════════════════════════════════════════

def reback_credit_note(cn_id, reback_by, comments=None):
    try:
        cn = locked(CreditNoteMaster, cn_id)
        if not cn:
            return res("Credit note not found", [], 404)
        if not cn.workflow_status.startswith("Pending"):
            return res("Credit note is not pending", [], 400)
        if not comments:
            return res("Comments required for reback", [], 400)

        allowed = is_current_approver(cn.project_code, _MODULE, cn.current_level, reback_by)
        if not allowed:
            return res("You are not the current approver", [], 403)

        cn.workflow_status    = "Reback"
        cn.locked             = False
        cn.correction_sent_at = datetime.utcnow()
        cn.updated_by         = reback_by
        cn.updated_at         = datetime.utcnow()

        create_history(
            project_code=cn.project_code, module_code=_MODULE,
            record_id=cn.id, level_no=cn.current_level,
            action="REBACK", action_by=reback_by, comments=comments,
        )

        db.session.commit()
        return res("Credit note sent for correction", {"id": cn.id, "workflowStatus": cn.workflow_status}, 200)

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)


# ══════════════════════════════════════════════════════════════════
# 8. REJECT
# ══════════════════════════════════════════════════════════════════

def reject_credit_note(cn_id, rejected_by, comments=None):
    try:
        cn = locked(CreditNoteMaster, cn_id)
        if not cn:
            return res("Credit note not found", [], 404)
        if not cn.workflow_status.startswith("Pending"):
            return res("Credit note is not pending", [], 400)
        if not comments:
            return res("Comments required for rejection", [], 400)

        allowed = is_current_approver(cn.project_code, _MODULE, cn.current_level, rejected_by)
        if not allowed:
            return res("You are not the current approver", [], 403)

        cn.workflow_status = "Rejected"
        cn.locked          = True
        cn.rejected_at     = datetime.utcnow()
        cn.rejected_by     = rejected_by
        cn.status          = "Inactive"
        cn.updated_by      = rejected_by
        cn.updated_at      = datetime.utcnow()

        create_history(
            project_code=cn.project_code, module_code=_MODULE,
            record_id=cn.id, level_no=cn.current_level,
            action="REJECT", action_by=rejected_by, comments=comments,
        )

        db.session.commit()
        return res("Credit note rejected", {"id": cn.id, "workflowStatus": cn.workflow_status}, 200)

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)


# ══════════════════════════════════════════════════════════════════
# 9. HISTORY
# ══════════════════════════════════════════════════════════════════

def get_credit_note_history(cn_id):
    try:
        cn = CreditNoteMaster.query.get(cn_id)
        if not cn:
            return res("Credit note not found", [], 404)

        rows = get_history(_MODULE, cn.id)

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

        steps = get_approval_steps(cn.project_code, _MODULE, cn, rows)

        return res("History fetched", {
            "workflowStatus": cn.workflow_status,
            "currentLevel":   cn.current_level,
            "approvalSteps":  steps,
            "history":        history,
        }, 200)

    except Exception as e:
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)


# ══════════════════════════════════════════════════════════════════
# 10. MY APPROVAL STATUS
# ══════════════════════════════════════════════════════════════════

def get_cn_my_approval_status(cn_id, user_id):
    try:
        cn = CreditNoteMaster.query.get(cn_id)
        if not cn:
            return res("Credit note not found", [], 404)
        data = get_my_approval_status(cn.project_code, _MODULE, cn, user_id)
        return res("Approval status", data, 200)
    except Exception as e:
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)


# ══════════════════════════════════════════════════════════════════
# 11. UUID LOOKUP
# ══════════════════════════════════════════════════════════════════

def get_credit_note_by_uuid(cn_uuid):
    try:
        cn = CreditNoteMaster.query.filter_by(credit_note_uuid=cn_uuid).first()
        if not cn:
            return res("Credit note not found", [], 404)
        return res("Credit note details fetched", _build_cn_payload(cn), 200)
    except Exception as e:
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)


def delete_credit_note(cn_id):
    try:
        cn = locked(CreditNoteMaster, cn_id)
        if not cn:
            return res("Credit Note not found", [], 404)
        if cn.locked:
            return res("Only draft Credit Note can be deleted", [], 400)
        from app.modules.finance.accounting.deletion_guard import check_posted_before_delete
        can_delete, msg = check_posted_before_delete("CreditNoteMaster", cn_id)
        if not can_delete:
            return res(msg, [], 400)
        CreditNoteGst.query.filter_by(credit_note_id=cn.id).delete()
        CreditNoteItem.query.filter_by(credit_note_id=cn.id).delete()
        saved = cn.attachment
        db.session.delete(cn)
        db.session.commit()
        delete_file_from_storage(saved)
        from app.modules.delete_manager.service import auto_complete_check
        auto_complete_check("CREDIT_NOTE", cn_id)
        return res("Credit Note deleted successfully", [], 200)
    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 400 if isinstance(e, ValueError) else 500)

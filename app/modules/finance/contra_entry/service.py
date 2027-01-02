from app.utils.date_utils import created_ts
from sqlalchemy.exc import SQLAlchemyError
from app.extensions import db
from datetime import datetime, date
from decimal import Decimal
import uuid as _uuid

from app.models.contraEntry import ContraEntryMaster, ContraEntryLine
from app.models.bankCash import BankCash
from app.response import res
from app.utils.date_utils import parse_entry_date, today_ist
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

_MODULE = "contra"


def _link_error():
    from app.modules.finance.bank_statement.service import LinkError
    return LinkError


def _bank_lines():
    from app.modules.finance.bank_statement import service as bs
    return bs


# ══════════════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════════════

def _fmt_date(d):
    if d is None:
        return None
    if isinstance(d, datetime):
        return d.strftime("%Y-%m-%d %H:%M")
    return d.strftime("%Y-%m-%d")


def _generate_voucher_no():
    last = (
        db.session.query(ContraEntryMaster.voucher_no)
        .order_by(ContraEntryMaster.id.desc())
        .with_for_update()
        .first()
    )
    num = 0
    if last and last[0] and last[0].startswith("CV"):
        try:
            num = int(last[0][2:])
        except Exception:
            num = 0
    return "CV" + str(num + 1).zfill(5)


def _build_line_payload(line):
    return {
        "id":             line.id,
        "slNo":           line.sl_no,
        "drCr":           line.dr_cr,
        "accountId":      line.account_id,
        "accountName":    line.account.bank_holder_name if line.account else None,
        "accountCode":    line.account.bank_code        if line.account else None,
        "accountType":    line.account.type             if line.account else None,
        "openingBalance": float(line.opening_balance or 0),
        "debitAmount":    float(line.debit_amount    or 0),
        "creditAmount":   float(line.credit_amount   or 0),
        # money in (Dr) raises a bank / cash balance, money out (Cr) lowers it
        "closingBalance": float((line.opening_balance or 0) + (line.debit_amount or 0) - (line.credit_amount or 0)),
    }


def _build_detail_payload(entry):
    return {
        "id":             entry.id,
        "voucherNo":      entry.voucher_no,
        "contraUuid":     entry.contra_uuid,
        "entryDate":      _fmt_date(entry.entry_date),
        "projectCode":    entry.project_code,
        "remarks":        entry.remarks,
        "totalAmount":    float(entry.total_amount or 0),
        "workflowStatus": entry.workflow_status,
        "currentLevel":   entry.current_level,
        "locked":         entry.locked,
        "createdBy":      entry.creator.username   if entry.creator   else None,
        "createdAt":      _fmt_date(entry.created_at),
        "submittedBy":    entry.submitter.username if entry.submitter else None,
        "submittedAt":    _fmt_date(entry.submitted_at),
        "approvedBy":     entry.approver.username  if entry.approver  else None,
        "finalApprovedAt": _fmt_date(entry.final_approved_at),
        "rejectedBy":     entry.rejector.username  if entry.rejector  else None,
        "rejectedAt":     _fmt_date(entry.rejected_at),
        "lines":          _lines_with_bank(entry),
    }


def _lines_with_bank(entry):
    """Each line + the bank statement line it is mapped to (one per account)."""
    try:
        mapped = _bank_lines().contra_line_payloads(entry)
    except Exception:
        mapped = {}
    out = []
    for l in entry.lines:
        p = _build_line_payload(l)
        p["bankTransaction"] = mapped.get(l.account_id)
        out.append(p)
    return out


def _summary_key(dr_type, cr_type):
    """Money moves FROM the Cr account TO the Dr account (Dr Bank / Cr Cash = cash deposited
    into the bank = Cash to Bank). Master types are 'BANK' / 'CASH' — compared case-blind."""
    to_, from_ = (dr_type or "").upper(), (cr_type or "").upper()
    return {("BANK", "CASH"): "bankToCash", ("CASH", "BANK"): "cashToBank",
            ("BANK", "BANK"): "bankToBank", ("CASH", "CASH"): "cashToCash"}.get((from_, to_))


def _acc_label(line):
    """'ICICI257' for a bank, 'CASH-KGOF' for cash — the holder name is the company on every account."""
    a = line.account if line is not None else None
    if a is None:
        return None
    return a.bank_code or a.bank_name or a.bank_holder_name


# ══════════════════════════════════════════════════════════════════
# 1. CREATE
# ══════════════════════════════════════════════════════════════════

def _lines_problem(lines, total_debit, total_credit):
    if total_debit <= 0:
        return "Enter the amount"
    if total_debit != total_credit:
        return "Total debit must equal total credit"
    if any(not l.get("accountId") for l in lines):
        return "Select the account on both lines"
    if len({int(l["accountId"]) for l in lines}) < 2:
        return "Debit and credit must be two different accounts"
    return None


def create_contra_entry(data, user_id):
    try:
        project_code = data.get("projectCode")
        if not project_code:
            return res("projectCode required", [], 400)

        allowed = is_creator(project_code, _MODULE, user_id)
        if not allowed:
            return res("You are not authorized to create contra entries", [], 403)

        lines_data = data.get("lines", [])
        if len(lines_data) < 2:
            return res("At least one Dr and one Cr line required", [], 400)

        total_debit  = sum(Decimal(str(l.get("debitAmount")  or 0)) for l in lines_data)
        total_credit = sum(Decimal(str(l.get("creditAmount") or 0)) for l in lines_data)
        problem = _lines_problem(lines_data, total_debit, total_credit)
        if problem:
            return res(problem, [], 400)

        entry = ContraEntryMaster(
            voucher_no      = _generate_voucher_no(),
            contra_uuid     = str(_uuid.uuid4()),
            entry_date      = parse_entry_date(data.get("entryDate")) or today_ist(),
            project_code    = project_code,
            remarks         = data.get("remarks"),
            total_amount    = total_debit,
            workflow_status = "Draft",
            current_level   = 0,
            locked          = False,
            created_by      = user_id,
        )
        db.session.add(entry)
        db.session.flush()

        for idx, row in enumerate(lines_data, start=1):
            opening  = Decimal(str(row.get("openingBalance") or 0))
            debit    = Decimal(str(row.get("debitAmount")    or 0))
            credit   = Decimal(str(row.get("creditAmount")   or 0))
            closing  = opening + debit - credit
            db.session.add(ContraEntryLine(
                contra_id       = entry.id,
                sl_no           = row.get("slNo") or idx,
                dr_cr           = row.get("drCr"),
                account_id      = row.get("accountId"),
                opening_balance = opening,
                debit_amount    = debit,
                credit_amount   = credit,
                closing_balance = closing,
            ))

        bs = _bank_lines()
        bs.sync_contra_lines(entry, lines_data, user_id, "Mapped on create")
        db.session.commit()

        return res("Contra entry created", {
            "id":         entry.id,
            "voucherNo":  entry.voucher_no,
            "contraUuid": entry.contra_uuid,
        }, 201)

    except (ValueError, _link_error()) as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 2. LIST
# ══════════════════════════════════════════════════════════════════

def get_contra_entry_list(data):
    try:
        project_code = data.get("projectCode")
        if not project_code:
            return res("projectCode required", [], 400)

        query = ContraEntryMaster.query.filter(
            ContraEntryMaster.project_code == project_code
        )

        if data.get("workflowStatus"):
            query = query.filter(ContraEntryMaster.workflow_status == data["workflowStatus"])

        if data.get("search"):
            term = f"%{data['search']}%"
            query = query.filter(ContraEntryMaster.voucher_no.ilike(term))

        if data.get("fromDate"):
            query = query.filter(ContraEntryMaster.entry_date >= data["fromDate"])

        if data.get("toDate"):
            query = query.filter(ContraEntryMaster.entry_date <= data["toDate"])

        rows = query.order_by(ContraEntryMaster.id.desc()).all()

        result = []
        summary = {k: Decimal("0") for k in ("bankToCash", "cashToBank", "bankToBank", "cashToCash")}

        for r in rows:
            dr_line = next((l for l in r.lines if l.dr_cr == "Dr"), None)
            cr_line = next((l for l in r.lines if l.dr_cr == "Cr"), None)

            debit_from = _acc_label(dr_line)
            credit_to  = _acc_label(cr_line)

            if r.workflow_status == "Approved":
                dr_type = dr_line.account.type if dr_line and dr_line.account else None
                cr_type = cr_line.account.type if cr_line and cr_line.account else None
                key = _summary_key(dr_type, cr_type)
                if key:
                    summary[key] = summary[key] + Decimal(str(r.total_amount or 0))

            result.append({
                "id":             r.id,
                "voucherNo":      r.voucher_no,
                "entryDate":      _fmt_date(r.entry_date),
                "debitFrom":      debit_from,
                "creditTo":       credit_to,
                "amount":         float(r.total_amount or 0),
                "workflowStatus": r.workflow_status,
                "createdBy":      r.creator.username if r.creator else None,
                "createdAt":      _fmt_date(r.created_at),
                "createdTs":      created_ts(r.created_at),
            })

        return res("Contra entry list fetched", {"list": result, "summary": {k: float(v) for k, v in summary.items()}}, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 3. DETAILS
# ══════════════════════════════════════════════════════════════════

def get_contra_entry_details(entry_id):
    try:
        entry = ContraEntryMaster.query.get(entry_id)
        if not entry:
            return res("Contra entry not found", [], 404)
        return res("Contra entry details fetched", _build_detail_payload(entry), 200)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 4. EDIT
# ══════════════════════════════════════════════════════════════════

def edit_contra_entry(entry_id, data, user_id):
    try:
        entry = locked(ContraEntryMaster, entry_id)
        if not entry:
            return res("Contra entry not found", [], 404)
        if entry.locked:
            return res("Contra entry is locked and cannot be edited", [], 400)
        if entry.workflow_status not in ("Draft", "Reback"):
            return res("Only Draft or Reback records can be edited", [], 400)

        allowed = is_creator(entry.project_code, _MODULE, user_id)
        if not allowed:
            return res("You are not authorized to edit this contra entry", [], 403)

        lines_data = data.get("lines", [])
        if len(lines_data) < 2:
            return res("At least one Dr and one Cr line required", [], 400)

        total_debit  = sum(Decimal(str(l.get("debitAmount")  or 0)) for l in lines_data)
        total_credit = sum(Decimal(str(l.get("creditAmount") or 0)) for l in lines_data)
        problem = _lines_problem(lines_data, total_debit, total_credit)
        if problem:
            return res(problem, [], 400)

        if data.get("remarks") is not None:
            entry.remarks = data["remarks"]
        if data.get("entryDate"):
            entry.entry_date = parse_entry_date(data["entryDate"])

        ContraEntryLine.query.filter_by(contra_id=entry.id).delete()
        db.session.flush()

        for idx, row in enumerate(lines_data, start=1):
            opening = Decimal(str(row.get("openingBalance") or 0))
            debit   = Decimal(str(row.get("debitAmount")    or 0))
            credit  = Decimal(str(row.get("creditAmount")   or 0))
            closing = opening + debit - credit
            db.session.add(ContraEntryLine(
                contra_id       = entry.id,
                sl_no           = row.get("slNo") or idx,
                dr_cr           = row.get("drCr"),
                account_id      = row.get("accountId"),
                opening_balance = opening,
                debit_amount    = debit,
                credit_amount   = credit,
                closing_balance = closing,
            ))

        entry.total_amount = total_debit

        if entry.workflow_status == "Reback":
            entry.correction_sent_at = None

        entry.updated_by = user_id
        entry.updated_at = datetime.utcnow()

        _bank_lines().sync_contra_lines(entry, lines_data, user_id)
        db.session.commit()

        return res("Contra entry updated", {"id": entry.id, "voucherNo": entry.voucher_no}, 200)

    except (ValueError, _link_error()) as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 5. SUBMIT
# ══════════════════════════════════════════════════════════════════

def submit_contra_entry(entry_id, user_id):
    try:
        entry = locked(ContraEntryMaster, entry_id)
        if not entry:
            return res("Contra entry not found", [], 404)
        if entry.workflow_status not in ("Draft", "Reback"):
            return res("Contra entry already submitted", [], 400)
        if not entry.lines:
            return res("Contra entry has no lines", [], 400)

        if entry.workflow_status == "Reback":
            entry.current_level = 0

        first_level = get_first_approver(entry.project_code, _MODULE)

        if not first_level:
            entry.workflow_status   = "Approved"
            entry.locked            = True
            entry.approved_by       = user_id
            entry.submitted_at      = datetime.utcnow()
            entry.final_approved_at = datetime.utcnow()
        else:
            entry.workflow_status = f"Pending_L{first_level.level_no}"
            entry.current_level   = first_level.level_no
            entry.locked          = True
            entry.submitted_at    = datetime.utcnow()

        create_history(
            project_code=entry.project_code,
            module_code=_MODULE,
            record_id=entry.id,
            level_no=entry.current_level,
            action="SUBMIT",
            action_by=user_id,
        )

        entry.submitted_by = user_id
        entry.updated_by   = user_id
        entry.updated_at   = datetime.utcnow()

        if entry.workflow_status == "Approved":
            db.session.flush()
            from app.modules.finance.accounting import post_or_error
            err = post_or_error("contra_entry", entry.id, user_id)
            if err:
                db.session.rollback()
                return res(err, [], 400)

        db.session.commit()

        return res("Contra entry submitted", {
            "id":             entry.id,
            "workflowStatus": entry.workflow_status,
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

def approve_contra_entry(entry_id, approved_by, comments=None):
    try:
        entry = locked(ContraEntryMaster, entry_id)
        if not entry:
            return res("Contra entry not found", [], 404)
        if not entry.workflow_status.startswith("Pending"):
            return res("Contra entry is not pending approval", [], 400)

        allowed = is_current_approver(entry.project_code, _MODULE, entry.current_level, approved_by)
        if not allowed:
            return res("You are not the current approver", [], 403)

        gap = get_gap_level(entry.project_code, _MODULE, entry.current_level)
        if gap:
            return res(f"L{gap} is not assigned. Please assign it before approving.", [], 400)

        next_level = get_next_approver(entry.project_code, _MODULE, entry.current_level)

        if next_level:
            create_history(
                project_code=entry.project_code, module_code=_MODULE,
                record_id=entry.id, level_no=entry.current_level,
                action="APPROVE", action_by=approved_by, comments=comments,
            )
            entry.current_level   = next_level.level_no
            entry.workflow_status = f"Pending_L{next_level.level_no}"
        else:
            create_history(
                project_code=entry.project_code, module_code=_MODULE,
                record_id=entry.id, level_no=entry.current_level,
                action="FINAL_APPROVE", action_by=approved_by, comments=comments,
            )
            entry.workflow_status   = "Approved"
            entry.locked            = True
            entry.approved_by       = approved_by
            entry.final_approved_at = datetime.utcnow()

        entry.updated_by = approved_by
        entry.updated_at = datetime.utcnow()

        if entry.workflow_status == "Approved":
            db.session.flush()
            from app.modules.finance.accounting import post_or_error
            err = post_or_error("contra_entry", entry.id, approved_by)
            if err:
                db.session.rollback()
                return res(err, [], 400)

        db.session.commit()

        return res("Contra entry approved", {
            "id":             entry.id,
            "workflowStatus": entry.workflow_status,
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

def reback_contra_entry(entry_id, reback_by, comments=None):
    try:
        entry = locked(ContraEntryMaster, entry_id)
        if not entry:
            return res("Contra entry not found", [], 404)
        if not entry.workflow_status.startswith("Pending"):
            return res("Contra entry is not pending", [], 400)
        if not comments:
            return res("Comments required for reback", [], 400)

        allowed = is_current_approver(entry.project_code, _MODULE, entry.current_level, reback_by)
        if not allowed:
            return res("You are not the current approver", [], 403)

        entry.workflow_status    = "Reback"
        entry.locked             = False
        entry.correction_sent_at = datetime.utcnow()
        entry.updated_by         = reback_by
        entry.updated_at         = datetime.utcnow()

        create_history(
            project_code=entry.project_code, module_code=_MODULE,
            record_id=entry.id, level_no=entry.current_level,
            action="REBACK", action_by=reback_by, comments=comments,
        )

        db.session.commit()

        return res("Contra entry sent for correction", {
            "id":             entry.id,
            "workflowStatus": entry.workflow_status,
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

def reject_contra_entry(entry_id, rejected_by, comments=None):
    try:
        entry = locked(ContraEntryMaster, entry_id)
        if not entry:
            return res("Contra entry not found", [], 404)
        if not entry.workflow_status.startswith("Pending"):
            return res("Contra entry is not pending", [], 400)
        if not comments:
            return res("Comments required for rejection", [], 400)

        allowed = is_current_approver(entry.project_code, _MODULE, entry.current_level, rejected_by)
        if not allowed:
            return res("You are not the current approver", [], 403)

        entry.workflow_status = "Rejected"
        _bank_lines().release_line(entry, rejected_by, "Rejected")
        entry.locked          = True
        entry.rejected_at     = datetime.utcnow()
        entry.rejected_by     = rejected_by
        entry.status          = "Inactive"
        entry.updated_by      = rejected_by
        entry.updated_at      = datetime.utcnow()

        create_history(
            project_code=entry.project_code, module_code=_MODULE,
            record_id=entry.id, level_no=entry.current_level,
            action="REJECT", action_by=rejected_by, comments=comments,
        )

        db.session.commit()

        return res("Contra entry rejected", {
            "id":             entry.id,
            "workflowStatus": entry.workflow_status,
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

def get_contra_entry_history(entry_id):
    try:
        entry = ContraEntryMaster.query.get(entry_id)
        if not entry:
            return res("Contra entry not found", [], 404)

        rows = get_history(_MODULE, entry.id)

        history = [
            {
                "id":        r.id,
                "action":    r.action,
                "level":     r.level_no,
                "comments":  r.comments,
                "actionBy":  r.user.username if r.user else None,
                "createdAt": (
                    r.created_at.strftime("%Y-%m-%d %H:%M:%S")
                    if r.created_at else None
                ),
            }
            for r in rows
        ]

        steps = get_approval_steps(entry.project_code, _MODULE, entry, rows)

        return res("History fetched", {
            "workflowStatus": entry.workflow_status,
            "currentLevel":   entry.current_level,
            "approvalSteps":  steps,
            "history":        history,
        }, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 10. MY APPROVAL STATUS
# ══════════════════════════════════════════════════════════════════

def get_contra_entry_my_approval_status(entry_id, user_id):
    try:
        entry = ContraEntryMaster.query.get(entry_id)
        if not entry:
            return res("Contra entry not found", [], 404)
        data = get_my_approval_status(entry.project_code, _MODULE, entry, user_id)
        return res("Approval status", data, 200)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 11. UUID LOOKUP (public)
# ══════════════════════════════════════════════════════════════════

def get_contra_entry_by_uuid(entry_uuid):
    try:
        entry = ContraEntryMaster.query.filter_by(contra_uuid=entry_uuid).first()
        if not entry:
            return res("Contra entry not found", [], 404)
        return res("Contra entry details fetched", _build_detail_payload(entry), 200)
    except Exception as e:
        return res(str(e), [], 500)


def delete_contra_entry(contra_id):
    try:
        contra = locked(ContraEntryMaster, contra_id)
        if not contra:
            return res("Contra Entry not found", [], 404)
        if contra.locked:
            return res("Only draft Contra Entry can be deleted", [], 400)
        from app.modules.finance.accounting.deletion_guard import check_posted_before_delete
        can_delete, msg = check_posted_before_delete("ContraEntryMaster", contra_id)
        if not can_delete:
            return res(msg, [], 400)
        from flask_jwt_extended import get_jwt_identity
        try:
            uid = int(get_jwt_identity())
        except Exception:
            uid = None
        _bank_lines().release_line(contra, uid, "Contra deleted")
        ContraEntryLine.query.filter_by(contra_id=contra.id).delete()
        db.session.delete(contra)
        db.session.commit()
        from app.modules.delete_manager.service import auto_complete_check
        auto_complete_check("CONTRA_ENTRY", contra_id)
        return res("Contra Entry deleted successfully", [], 200)
    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)

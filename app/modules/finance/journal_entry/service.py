from app.utils.date_utils import created_ts
from sqlalchemy.exc import SQLAlchemyError
from app.extensions import db
from app.utils.pagination import paginate_query
from datetime import datetime, date
from decimal import Decimal
import uuid as _uuid

from app.models.journalEntry import JournalEntryMaster, JournalEntryLine
from app.models.cc_code import CCCode
from app.models.vendor import Vendor
from app.models.journalVoucher import PettyCashJournalVoucher, PettyCashJournalLine
from app.response import res
from app.utils.date_utils import parse_entry_date, today_ist

def _resolve_ref_bill_doc_no(ref_bill_type, ref_bill_id):
    """Return a display doc number for the linked adjustment bill reference."""
    if not ref_bill_type or not ref_bill_id:
        return None
    try:
        if ref_bill_type == "sale_bill":
            from app.models.saleBill import SaleBillMaster
            bill = SaleBillMaster.query.get(ref_bill_id)
            return bill.sale_bill_no if bill else None
        if ref_bill_type == "purchase_bill":
            from app.models.purchaseBill import PurchaseBillMaster
            bill = PurchaseBillMaster.query.get(ref_bill_id)
            return bill.purchase_bill_no if bill else None
        if ref_bill_type == "receipt_billing":
            from app.models.saleReceiptBilling import SaleReceiptBillingMaster
            bill = SaleReceiptBillingMaster.query.get(ref_bill_id)
            return bill.erp_no if bill else None
    except Exception:
        return None
    return None
from app.utils.date_utils import parse_date
from app.modules.finance.journal_entry.recurring import parse_recurring_fields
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

_MODULE = "journal"


# ══════════════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════════════

def _fmt_date(d):
    if d is None:
        return None
    if isinstance(d, datetime):
        return d.strftime("%Y-%m-%d %H:%M")
    return d.strftime("%Y-%m-%d")


_MODE_PREFIX = {
    "new_voucher": "JV",
    "bulk_docket": "JB",
    "adjustment":  "JA",
}


def _generate_voucher_no(mode="new_voucher"):
    prefix = _MODE_PREFIX.get(mode, "JV")
    last = (
        db.session.query(JournalEntryMaster.voucher_no)
        .filter(JournalEntryMaster.voucher_no.like(f"{prefix}%"))
        .order_by(JournalEntryMaster.id.desc())
        .with_for_update()
        .first()
    )
    num = 0
    if last and last[0] and last[0].startswith(prefix):
        try:
            num = int(last[0][len(prefix):])
        except Exception:
            num = 0
    return prefix + str(num + 1).zfill(5)


SINGLE_ENTRY_MODES = ("new_voucher", "bulk_docket")


def check_lines(lines, entry_mode="new_voucher"):
    """
    (total debit, total credit) of the lines sent by the form.
    Raises ValueError when they could not be posted: a line without exactly one
    account, an amount on the wrong side, or Dr <> Cr.

    Single entry (Dr lines only) is allowed for a New Voucher / Bulk Docket: it
    has no creditor, so nothing is posted until it is paid — the payment then
    books Dr expense / Cr bank (posting_rules._direct_payment_rows).
    """
    if not lines:
        raise ValueError("At least one Dr line required")
    dr = cr = Decimal("0")
    n_dr = n_cr = 0
    for i, l in enumerate(lines, start=1):
        side = l.get("drCr")
        if side not in ("Dr", "Cr"):
            raise ValueError(f"Line {i}: choose Dr or Cr")
        if bool(l.get("ccId")) == bool(l.get("vendorId")):
            raise ValueError(f"Line {i}: select one account (CC code or vendor)")
        debit  = Decimal(str(l.get("debitAmount")  or 0))
        credit = Decimal(str(l.get("creditAmount") or 0))
        own, other = (debit, credit) if side == "Dr" else (credit, debit)
        if own <= 0 or other != 0:
            raise ValueError(f"Line {i}: enter an amount greater than 0 on the {side} side only")
        dr, cr = dr + debit, cr + credit
        n_dr, n_cr = n_dr + (side == "Dr"), n_cr + (side == "Cr")
    if not n_dr:
        raise ValueError("At least one Dr line required")
    if not n_cr:
        if entry_mode not in SINGLE_ENTRY_MODES:
            raise ValueError("At least one Cr line required")
        return dr, cr
    if dr != cr:
        raise ValueError(f"Total debit ({dr:,.2f}) must equal total credit ({cr:,.2f})")
    return dr, cr


def _check_saved_lines(entry):
    """Same check on a saved voucher, before it is submitted (older drafts)."""
    return check_lines([{"drCr": l.dr_cr, "ccId": l.cc_id, "vendorId": l.vendor_id,
                         "debitAmount": l.debit_amount, "creditAmount": l.credit_amount}
                        for l in entry.lines], entry.entry_mode or "new_voucher")


def _build_line_payload(line):
    cc_code = cc_name = None
    vendor_code = vendor_name = None

    if line.cc:
        cc_code = line.cc.cc_code
        cc_name = line.cc.cc_name
    if line.vendor:
        vendor_code = line.vendor.ledger_code
        vendor_name = line.vendor.ledger_name

    # unified display fields (whichever is populated)
    account_code = cc_code or vendor_code
    account_name = cc_name or vendor_name or line.customer_ref

    return {
        "id":             line.id,
        "slNo":           line.sl_no,
        "accountType":    line.account_type,
        "drCr":           line.dr_cr,
        "ccId":           line.cc_id,
        "ccCode":         cc_code,
        "ccName":         cc_name,
        "vendorId":       line.vendor_id,
        "vendorCode":     vendor_code,
        "vendorName":     vendor_name,
        "customerRef":    line.customer_ref,
        "accountCode":    account_code,
        "accountName":    account_name,
        "debitAmount":  float(line.debit_amount  or 0),
        "creditAmount": float(line.credit_amount or 0),
    }


def _build_detail_payload(entry):
    return {
        "id":              entry.id,
        "voucherNo":       entry.voucher_no,
        "journalUuid":     entry.journal_uuid,
        "entryDate":       _fmt_date(entry.entry_date),
        "entryMode":       entry.entry_mode or "new_voucher",
        "projectCode":     entry.project_code,
        "remarks":         entry.remarks,
        "totalDebit":      float(entry.total_debit  or 0),
        "totalCredit":     float(entry.total_credit or 0),
        "workflowStatus":  entry.workflow_status,
        "currentLevel":    entry.current_level,
        "locked":          entry.locked,
        "createdBy":       entry.creator.username   if entry.creator   else None,
        "createdAt":       _fmt_date(entry.created_at),
        "submittedBy":     entry.submitter.username if entry.submitter else None,
        "submittedAt":     _fmt_date(entry.submitted_at),
        "approvedBy":      entry.approver.username  if entry.approver  else None,
        "finalApprovedAt": _fmt_date(entry.final_approved_at),
        "rejectedBy":      entry.rejector.username  if entry.rejector  else None,
        "rejectedAt":      _fmt_date(entry.rejected_at),
        "lines":           [_build_line_payload(l) for l in entry.lines],
        "refBillType":     entry.ref_bill_type,
        "refBillId":       entry.ref_bill_id,
        "refBillDocNo":    _resolve_ref_bill_doc_no(entry.ref_bill_type, entry.ref_bill_id),
        "isRecurring":       bool(entry.is_recurring),
        "recurringDay":      entry.recurring_day,
        "recurringEndDate":  _fmt_date(entry.recurring_end_date),
        "recurringSourceId": entry.recurring_source_id,
        "recurringSourceNo": entry.recurring_source.voucher_no if entry.recurring_source else None,
        "recurringPeriod":   entry.recurring_period,
    }


# ══════════════════════════════════════════════════════════════════
# 1. CREATE
# ══════════════════════════════════════════════════════════════════

def create_journal_entry(data, user_id):
    try:
        project_code = data.get("projectCode")
        if not project_code:
            return res("projectCode required", [], 400)

        allowed = is_creator(project_code, _MODULE, user_id)
        if not allowed:
            return res("You are not authorized to create journal entries", [], 403)

        lines_data = data.get("lines", [])
        try:
            total_debit, total_credit = check_lines(lines_data, data.get("entryMode") or "new_voucher")
        except ValueError as ve:
            return res(str(ve), [], 400)

        entry_mode = data.get("entryMode", "new_voucher")
        if entry_mode not in _MODE_PREFIX:
            entry_mode = "new_voucher"

        # A Bulk Docket is reimbursed by ONE journal. Linking it to a second
        # journal would book the staff payable (and the payment) twice.
        if entry_mode == "bulk_docket" and data.get("docketIds"):
            taken = (PettyCashJournalVoucher.query
                     .join(JournalEntryMaster, JournalEntryMaster.id == PettyCashJournalVoucher.linked_journal_id)
                     .filter(PettyCashJournalVoucher.id.in_([int(d) for d in data["docketIds"]]),
                             JournalEntryMaster.workflow_status.notin_(("Rejected", "Cancelled", "Deleted")))
                     .all())
            if taken:
                return res("Bulk docket already journalised: "
                           + ", ".join(t.voucher_no or str(t.id) for t in taken), [], 400)

        ref_type = data.get("refBillType") or None
        ref_id   = int(data["refBillId"]) if data.get("refBillId") else None

        entry_date = parse_entry_date(data.get("entryDate"), "Date") or today_ist()
        try:
            is_rec, rec_day, rec_end = parse_recurring_fields(data, entry_mode, entry_date)
        except ValueError as ve:
            return res(str(ve), [], 400)

        entry = JournalEntryMaster(
            voucher_no      = _generate_voucher_no(entry_mode),
            journal_uuid    = str(_uuid.uuid4()),
            entry_date      = entry_date,
            project_code    = project_code,
            entry_mode      = entry_mode,
            remarks         = data.get("remarks"),
            total_debit     = total_debit,
            total_credit    = total_credit,
            ref_bill_type   = ref_type,
            ref_bill_id     = ref_id,
            is_recurring       = is_rec,
            recurring_day      = rec_day,
            recurring_end_date = rec_end,
            workflow_status = "Draft",
            current_level   = 0,
            locked          = False,
            created_by      = user_id,
        )
        db.session.add(entry)
        db.session.flush()

        for idx, row in enumerate(lines_data, start=1):
            debit        = Decimal(str(row.get("debitAmount")  or 0))
            credit       = Decimal(str(row.get("creditAmount") or 0))
            cc_id        = row.get("ccId")
            vendor_id    = row.get("vendorId")
            acc_type     = "CC" if cc_id else "Vendor"
            db.session.add(JournalEntryLine(
                journal_id    = entry.id,
                sl_no         = row.get("slNo") or idx,
                account_type  = acc_type,
                dr_cr         = row.get("drCr"),
                cc_id         = cc_id,
                vendor_id     = vendor_id,
                debit_amount  = debit,
                credit_amount = credit,
            ))

        db.session.commit()

        # Mark dockets as journalized so they won't appear in the picker again
        if entry_mode == "bulk_docket":
            docket_ids = data.get("docketIds") or []
            if docket_ids:
                PettyCashJournalVoucher.query.filter(
                    PettyCashJournalVoucher.id.in_([int(d) for d in docket_ids])
                ).update({"linked_journal_id": entry.id}, synchronize_session=False)
                db.session.commit()

        return res("Journal entry created", {
            "id":          entry.id,
            "voucherNo":   entry.voucher_no,
            "journalUuid": entry.journal_uuid,
        }, 201)

    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 2. LIST
# ══════════════════════════════════════════════════════════════════

def get_journal_entry_list(data):
    try:
        project_code = data.get("projectCode")
        if not project_code:
            return res("projectCode required", [], 400)

        query = JournalEntryMaster.query.filter(
            JournalEntryMaster.project_code == project_code
        )

        if data.get("workflowStatus"):
            query = query.filter(JournalEntryMaster.workflow_status == data["workflowStatus"])

        if data.get("search"):
            term = f"%{data['search']}%"
            query = query.filter(JournalEntryMaster.voucher_no.ilike(term))

        # recurring=all → templates + auto-created copies; template | generated → one kind
        rec = (data.get("recurring") or "").strip().lower()
        if rec in ("1", "true", "yes", "all"):
            query = query.filter(db.or_(JournalEntryMaster.is_recurring.is_(True),
                                        JournalEntryMaster.recurring_source_id.isnot(None)))
        elif rec == "template":
            query = query.filter(JournalEntryMaster.is_recurring.is_(True))
        elif rec == "generated":
            query = query.filter(JournalEntryMaster.recurring_source_id.isnot(None))

        if data.get("fromDate"):
            query = query.filter(JournalEntryMaster.entry_date >= data["fromDate"])

        if data.get("toDate"):
            query = query.filter(JournalEntryMaster.entry_date <= data["toDate"])

        rows = paginate_query(query.order_by(JournalEntryMaster.id.desc()))[0]

        def _cr_label(entry):
            for line in entry.lines:
                if float(line.credit_amount or 0) > 0:
                    if line.vendor:
                        parts = [p for p in [line.vendor.ledger_code, line.vendor.ledger_name] if p]
                        return " - ".join(parts)
                    if line.cc:
                        parts = [p for p in [line.cc.cc_code, line.cc.cc_name] if p]
                        return " - ".join(parts)
            return None

        result = [
            {
                "id":             r.id,
                "voucherNo":      r.voucher_no,
                "entryDate":      _fmt_date(r.entry_date),
                "entryMode":      r.entry_mode or "new_voucher",
                "totalDebit":     float(r.total_debit  or 0),
                "totalCredit":    float(r.total_credit or 0),
                "workflowStatus": r.workflow_status,
                "createdBy":      r.creator.username if r.creator else None,
                "createdAt":      _fmt_date(r.created_at),
                "createdTs":      created_ts(r.created_at),
                "crName":         _cr_label(r),
                "isRecurring":       bool(r.is_recurring),
                "recurringDay":      r.recurring_day,
                "recurringSourceId": r.recurring_source_id,
            }
            for r in rows
        ]

        return res("Journal entry list fetched", {"list": result}, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 3. GET BY ID
# ══════════════════════════════════════════════════════════════════

def get_journal_entry_details(entry_id):
    try:
        entry = JournalEntryMaster.query.get(entry_id)
        if not entry:
            return res("Journal entry not found", [], 404)
        return res("Journal entry fetched", _build_detail_payload(entry), 200)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 4. GET BY UUID (public)
# ══════════════════════════════════════════════════════════════════

def get_journal_entry_by_uuid(entry_uuid):
    try:
        entry = JournalEntryMaster.query.filter_by(journal_uuid=entry_uuid).first()
        if not entry:
            return res("Journal entry not found", [], 404)
        return res("Journal entry fetched", _build_detail_payload(entry), 200)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 5. EDIT
# ══════════════════════════════════════════════════════════════════

def edit_journal_entry(entry_id, data, user_id):
    try:
        entry = JournalEntryMaster.query.get(entry_id)
        if not entry:
            return res("Journal entry not found", [], 404)
        if entry.locked:
            return res("Journal entry is locked and cannot be edited", [], 400)
        if entry.workflow_status not in ("Draft", "Reback"):
            return res("Only Draft or Reback records can be edited", [], 400)

        allowed = is_creator(entry.project_code, _MODULE, user_id)
        if not allowed:
            return res("You are not authorized to edit this journal entry", [], 403)

        lines_data = data.get("lines", [])
        try:
            total_debit, total_credit = check_lines(lines_data, entry.entry_mode or "new_voucher")
        except ValueError as ve:
            return res(str(ve), [], 400)

        if data.get("entryDate"):
            entry.entry_date = parse_entry_date(data["entryDate"], "Date") or entry.entry_date

        if data.get("remarks") is not None:
            entry.remarks = data["remarks"]

        if "isRecurring" in data and not entry.recurring_source_id:
            try:
                is_rec, rec_day, rec_end = parse_recurring_fields(
                    data, entry.entry_mode or "new_voucher", entry.entry_date)
            except ValueError as ve:
                return res(str(ve), [], 400)
            entry.is_recurring       = is_rec
            entry.recurring_day      = rec_day
            entry.recurring_end_date = rec_end

        if "refBillType" in data:
            entry.ref_bill_type = data.get("refBillType") or None
        if "refBillId" in data:
            entry.ref_bill_id = int(data["refBillId"]) if data.get("refBillId") else None

        JournalEntryLine.query.filter_by(journal_id=entry.id).delete()
        db.session.flush()

        for idx, row in enumerate(lines_data, start=1):
            debit        = Decimal(str(row.get("debitAmount")  or 0))
            credit       = Decimal(str(row.get("creditAmount") or 0))
            cc_id        = row.get("ccId")
            vendor_id    = row.get("vendorId")
            acc_type     = "CC" if cc_id else "Vendor"
            db.session.add(JournalEntryLine(
                journal_id   = entry.id,
                sl_no        = row.get("slNo") or idx,
                account_type = acc_type,
                dr_cr        = row.get("drCr"),
                cc_id        = cc_id,
                vendor_id    = vendor_id,
                debit_amount  = debit,
                credit_amount = credit,
            ))

        entry.total_debit  = total_debit
        entry.total_credit = total_credit

        if entry.workflow_status == "Reback":
            entry.correction_sent_at = None

        entry.updated_by = user_id
        entry.updated_at = datetime.utcnow()

        db.session.commit()

        return res("Journal entry updated", {"id": entry.id, "voucherNo": entry.voucher_no}, 200)

    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 6. SUBMIT
# ══════════════════════════════════════════════════════════════════

def submit_journal_entry(entry_id, user_id):
    try:
        entry = JournalEntryMaster.query.get(entry_id)
        if not entry:
            return res("Journal entry not found", [], 404)
        if entry.workflow_status not in ("Draft", "Reback"):
            return res("Journal entry already submitted", [], 400)
        if not entry.lines:
            return res("Journal entry has no lines", [], 400)
        try:
            _check_saved_lines(entry)
        except ValueError as ve:
            return res(f"{ve}. Edit the journal and save it again.", [], 400)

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
            err = post_or_error("journal_entry", entry.id, user_id)
            if err:
                db.session.rollback()
                return res(err, [], 400)

        db.session.commit()

        return res("Journal entry submitted", {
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
# 7. APPROVE
# ══════════════════════════════════════════════════════════════════

def approve_journal_entry(entry_id, approved_by, comments=None):
    try:
        entry = JournalEntryMaster.query.get(entry_id)
        if not entry:
            return res("Journal entry not found", [], 404)
        if not entry.workflow_status.startswith("Pending"):
            return res("Journal entry is not pending approval", [], 400)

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
            err = post_or_error("journal_entry", entry.id, approved_by)
            if err:
                db.session.rollback()
                return res(err, [], 400)

        db.session.commit()

        return res("Journal entry approved", {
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
# 8. REBACK
# ══════════════════════════════════════════════════════════════════

def reback_journal_entry(entry_id, reback_by, comments=None):
    try:
        entry = JournalEntryMaster.query.get(entry_id)
        if not entry:
            return res("Journal entry not found", [], 404)
        if not entry.workflow_status.startswith("Pending"):
            return res("Journal entry is not pending", [], 400)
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

        return res("Journal entry sent for correction", {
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
# 9. REJECT
# ══════════════════════════════════════════════════════════════════

def reject_journal_entry(entry_id, rejected_by, comments=None):
    try:
        entry = JournalEntryMaster.query.get(entry_id)
        if not entry:
            return res("Journal entry not found", [], 404)
        if not entry.workflow_status.startswith("Pending"):
            return res("Journal entry is not pending", [], 400)
        if not comments:
            return res("Comments required for rejection", [], 400)

        allowed = is_current_approver(entry.project_code, _MODULE, entry.current_level, rejected_by)
        if not allowed:
            return res("You are not the current approver", [], 403)

        entry.workflow_status = "Rejected"
        # its Bulk Dockets can be journalised again
        PettyCashJournalVoucher.query.filter_by(linked_journal_id=entry.id).update(
            {"linked_journal_id": None}, synchronize_session=False)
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

        return res("Journal entry rejected", {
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
# 10. HISTORY
# ══════════════════════════════════════════════════════════════════

def get_journal_entry_history(entry_id):
    try:
        entry = JournalEntryMaster.query.get(entry_id)
        if not entry:
            return res("Journal entry not found", [], 404)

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
# 11. MY APPROVAL STATUS
# ══════════════════════════════════════════════════════════════════

def get_journal_entry_my_approval_status(entry_id, user_id):
    try:
        entry = JournalEntryMaster.query.get(entry_id)
        if not entry:
            return res("Journal entry not found", [], 404)
        data = get_my_approval_status(entry.project_code, _MODULE, entry, user_id)
        return res("Approval status", data, 200)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 12. DR LINES BY CC CODE
# ══════════════════════════════════════════════════════════════════

def get_dr_lines_by_cc(cc_id, params):
    try:
        project_code = params.get("projectCode")
        query = (
            db.session.query(JournalEntryLine, JournalEntryMaster)
            .join(JournalEntryMaster, JournalEntryLine.journal_id == JournalEntryMaster.id)
            .filter(
                JournalEntryLine.cc_id == cc_id,
                JournalEntryLine.dr_cr == "Dr",
            )
        )
        if project_code:
            query = query.filter(JournalEntryMaster.project_code == project_code)
        if params.get("fromDate"):
            query = query.filter(JournalEntryMaster.entry_date >= params["fromDate"])
        if params.get("toDate"):
            query = query.filter(JournalEntryMaster.entry_date <= params["toDate"])
        if params.get("workflowStatus"):
            query = query.filter(JournalEntryMaster.workflow_status == params["workflowStatus"])

        rows = query.order_by(JournalEntryMaster.entry_date.desc()).all()

        result = [
            {
                "lineId":          line.id,
                "slNo":            line.sl_no,
                "journalId":       master.id,
                "voucherNo":       master.voucher_no,
                "entryDate":       _fmt_date(master.entry_date),
                "projectCode":     master.project_code,
                "workflowStatus":  master.workflow_status,
                "debitAmount":     float(line.debit_amount    or 0),
                "remarks":         master.remarks,
            }
            for line, master in rows
        ]

        total_debit = sum(r["debitAmount"] for r in result)
        return res("Dr lines fetched by CC", {"list": result, "totalDebit": total_debit}, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 13. DR LINES BY VENDOR
# ══════════════════════════════════════════════════════════════════

def get_dr_lines_by_vendor(vendor_id, params):
    try:
        project_code = params.get("projectCode")
        query = (
            db.session.query(JournalEntryLine, JournalEntryMaster)
            .join(JournalEntryMaster, JournalEntryLine.journal_id == JournalEntryMaster.id)
            .filter(
                JournalEntryLine.vendor_id == vendor_id,
                JournalEntryLine.dr_cr == "Dr",
            )
        )
        if project_code:
            query = query.filter(JournalEntryMaster.project_code == project_code)
        if params.get("fromDate"):
            query = query.filter(JournalEntryMaster.entry_date >= params["fromDate"])
        if params.get("toDate"):
            query = query.filter(JournalEntryMaster.entry_date <= params["toDate"])
        if params.get("workflowStatus"):
            query = query.filter(JournalEntryMaster.workflow_status == params["workflowStatus"])

        rows = query.order_by(JournalEntryMaster.entry_date.desc()).all()

        result = [
            {
                "lineId":          line.id,
                "slNo":            line.sl_no,
                "journalId":       master.id,
                "voucherNo":       master.voucher_no,
                "entryDate":       _fmt_date(master.entry_date),
                "projectCode":     master.project_code,
                "workflowStatus":  master.workflow_status,
                "debitAmount":     float(line.debit_amount    or 0),
                "remarks":         master.remarks,
            }
            for line, master in rows
        ]

        total_debit = sum(r["debitAmount"] for r in result)
        return res("Dr lines fetched by Vendor", {"list": result, "totalDebit": total_debit}, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 14. APPROVED DOCKETS (for Bulk Docket mode)
# ══════════════════════════════════════════════════════════════════

def get_ref_bills(params):
    """Return all approved Sale Bills, Purchase Bills, and Receipt Billings for a project in a unified list."""
    try:
        project_code = (params.get("projectCode") or "").strip()
        if not project_code:
            return res("projectCode required", [], 400)

        from app.models.saleBill import SaleBillMaster
        from app.models.purchaseBill import PurchaseBillMaster
        from app.models.saleReceiptBilling import SaleReceiptBillingMaster

        result = []

        for bill in SaleBillMaster.query.filter_by(project_code=project_code, workflow_status="Approved").all():
            result.append({
                "billType":  "sale_bill",
                "billLabel": "Sale Bill",
                "id":        bill.id,
                "docNo":     bill.sale_bill_no,
                "date":      _fmt_date(bill.invoice_date),
                "amount":    float(bill.total_invoice_amount or 0),
                "party":     None,
            })

        for bill in PurchaseBillMaster.query.filter_by(project_code=project_code, workflow_status="Approved").all():
            vendor = bill.vendor
            result.append({
                "billType":  "purchase_bill",
                "billLabel": "Purchase Bill",
                "id":        bill.id,
                "docNo":     bill.purchase_bill_no,
                "date":      _fmt_date(bill.processing_date),
                "amount":    float(bill.total_invoice_amount or 0),
                "party":     vendor.ledger_name if vendor else None,
            })

        for bill in SaleReceiptBillingMaster.query.filter_by(project_code=project_code, workflow_status="Approved").all():
            result.append({
                "billType":  "receipt_billing",
                "billLabel": "Receipt Billing",
                "id":        bill.id,
                "docNo":     bill.erp_no or bill.srb_no,
                "date":      _fmt_date(bill.created_at),
                "amount":    float(bill.total_invoice_amount or 0),
                "party":     None,
            })

        return res("Ref bills fetched", result, 200)

    except Exception as e:
        return res(str(e), [], 500)


def get_approved_dockets(params):
    try:
        project_code = params.get("projectCode")
        if not project_code:
            return res("projectCode required", [], 400)

        dockets = (
            PettyCashJournalVoucher.query
            .filter(
                PettyCashJournalVoucher.project_code == project_code,
                PettyCashJournalVoucher.workflow_status == "Approved",
                PettyCashJournalVoucher.linked_journal_id == None,  # noqa: E711
            )
            .order_by(PettyCashJournalVoucher.voucher_date.desc())
            .all()
        )

        result = []
        for d in dockets:
            lines = sorted(d.lines, key=lambda x: x.sl_no)
            result.append({
                "id":          d.id,
                "voucherNo":   d.voucher_no,
                "voucherDate": _fmt_date(d.voucher_date),
                "fundSource":  d.fund_source,
                "totalAmount": float(d.total_amount or 0),
                "lines": [
                    {
                        "id":          ln.id,
                        "slNo":        ln.sl_no,
                        "ccCode":      ln.cc_code,
                        "ccName":      ln.cc_name,
                        "description": ln.short_description,
                        "amount":      float(ln.amount or 0),
                    }
                    for ln in lines
                ],
            })

        return res("Approved dockets fetched", {"list": result}, 200)

    except Exception as e:
        return res(str(e), [], 500)

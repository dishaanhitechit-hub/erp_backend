from app.utils.date_utils import created_ts
from app.modules.finance.fund_head.ledger import (
    FundHeadError, _receipt_bank, problem_for as fund_problem_for, split_payload as fund_split_payload,
)
from app.modules.finance.fund_head.loans import (
    apply_receipt_parts, cancel_repayments, existing_repayments, plan_repayments, post_repayments, repayments_for_edit,
)
from decimal import Decimal
from app.extensions import db
from app.utils.pagination import paginate_query
from datetime import datetime, date
from types import SimpleNamespace
import uuid as _uuid

from app.models.saleReceipt import SaleReceiptMaster
from app.models.ogSaleOrder import OgSaleOrderMaster
from app.response import res
from app.utils.date_utils import parse_entry_date, today_ist
from app.modules.finance.bank_statement.service import (
    LinkError, sync_line as _sync_bank_line, reconcile_line as _reconcile_bank_line,
    release_line as _release_bank_line, line_payload as _bank_line_payload, set_receipt_date,
)
from app.utils.row_lock import locked


def _fmt_date(d):
    if d is None:
        return None
    if isinstance(d, datetime):
        return d.strftime("%Y-%m-%d %H:%M")
    return d.strftime("%Y-%m-%d")


def _generate_receipt_no():
    last = (
        db.session.query(SaleReceiptMaster.receipt_no)
        .order_by(SaleReceiptMaster.id.desc())
        .with_for_update()
        .first()
    )
    num = 0
    if last:
        try:
            num = int(last[0])
        except Exception:
            num = 0
    return str(num + 1).zfill(3)


# ══════════════════════════════════════════════════════════════════
# 1. APPROVED OG SALE ORDERS  (lookup for child billing reference)
# ══════════════════════════════════════════════════════════════════

def get_og_sale_orders(data):
    """Return all Approved OG Sale Orders for a project."""
    try:
        project_code = (data.get("projectCode") or "").strip()
        if not project_code:
            return res("projectCode required", [], 400)

        orders = OgSaleOrderMaster.query.filter(
            OgSaleOrderMaster.project_code    == project_code,
            OgSaleOrderMaster.workflow_status == "Approved",
        ).order_by(OgSaleOrderMaster.id.desc()).all()

        result = [
            {
                "id":              o.id,
                "erpDocNumber":   o.erp_no,
                "ogSaleOrderDate": _fmt_date(o.og_sale_order_date),
                "orderTitle":      o.order_title,
                "totalAmount":     float(o.total_amount or 0),
            }
            for o in orders
        ]

        return res("OG sale orders fetched", result, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 2. CREATE PARENT RECEIPT
# ══════════════════════════════════════════════════════════════════

def create_sale_receipt(data, user_id):
    try:
        project_code = (data.get("projectCode") or "").strip()
        if not project_code:
            return res("projectCode required", [], 400)

        receipt = SaleReceiptMaster(
            receipt_no      = _generate_receipt_no(),
            receipt_uuid    = str(_uuid.uuid4()),
            entry_date      = parse_entry_date(data.get("entryDate")) or today_ist(),
            project_code    = project_code,
            payment_mode    = data.get("paymentMode"),
            cash_ac_id      = data.get("cashAcId") or None,
            bank_ac_id      = data.get("bankAcId") or None,
            utr_voucher_no  = data.get("utrVoucherNo"),
            payment_remarks = data.get("paymentRemarks"),
            total_amount    = Decimal(str(data.get("totalAmount") or 0)),
            created_by      = user_id,
        )
        # the project's open loans are repaid first; the rest goes to the chosen heads / saved percentages
        repayments, _ = plan_repayments(project_code, _receipt_bank(receipt), receipt.total_amount, lock=True)
        apply_receipt_parts(receipt, data, repayments, use_default=True)
        problem = fund_problem_for(receipt)
        if problem:
            db.session.rollback()
            return res(problem, [], 400)
        db.session.add(receipt)
        db.session.flush()
        # Bank statement CR line: a receipt has no approval, so it is reconciled on save.
        # Before the repayments: they are dated like the receipt, which takes the bank date.
        if _sync_bank_line(receipt, data, user_id):
            _reconcile_bank_line(receipt, user_id, "Receipt saved")
            set_receipt_date(receipt)
        post_repayments(receipt, repayments, user_id)
        db.session.commit()

        return res("Sale receipt created", {
            "id":          receipt.id,
            "receiptNo":   receipt.receipt_no,
            "receiptUuid": receipt.receipt_uuid,
            "loanRepaid":  float(sum(p.amount for p in repayments)),
        }, 201)

    except (FundHeadError, LinkError, ValueError) as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 3. LIST
# ══════════════════════════════════════════════════════════════════

def get_sale_receipt_list(data):
    try:
        project_code = data.get("projectCode")
        if not project_code:
            return res("projectCode required", [], 400)

        query = SaleReceiptMaster.query.filter(
            SaleReceiptMaster.project_code == project_code
        )

        if data.get("search"):
            term = f"%{data.get('search')}%"
            query = query.filter(
                db.or_(
                    SaleReceiptMaster.receipt_no.ilike(term),
                    SaleReceiptMaster.utr_voucher_no.ilike(term),
                )
            )

        rows = paginate_query(query.order_by(SaleReceiptMaster.id.desc()))[0]

        result = [
            {
                "id":             r.id,
                "receiptNo":      r.receipt_no,
                "entryDate":      _fmt_date(r.entry_date),
                "utrVoucherNo":   r.utr_voucher_no,
                "paymentMode":    r.payment_mode,
                "totalAmount":    float(r.total_amount or 0),
                "fundHead":       r.fund_head.path() if r.fund_head else None,
                "billingCount":   len(r.billings),
                "createdBy":      r.creator.username if r.creator else None,
                "createdAt":      _fmt_date(r.created_at),
                "createdTs":      created_ts(r.created_at),
            }
            for r in rows
        ]

        return res("Sale receipt list fetched", result, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 4. DETAILS
# ══════════════════════════════════════════════════════════════════

def get_sale_receipt_details(receipt_id):
    try:
        receipt = SaleReceiptMaster.query.get(receipt_id)
        if not receipt:
            return res("Sale receipt not found", [], 404)

        billings = [
            {
                "id":                 b.id,
                "srbNo":              b.srb_no,
                "erpDocNumber":       b.erp_no,
                "certifiedBillNo":    b.bill_abstract_no,
                "invoiceNo":          b.invoice_no,
                "invoiceDate":        _fmt_date(b.invoice_date),
                "basicAmount":        float(b.basic_amount         or 0),
                "gstAmount":          float(b.gst_amount           or 0),
                "totalInvoiceAmount": float(b.total_invoice_amount or 0),
                "workflowStatus":     b.workflow_status,
            }
            for b in receipt.billings
        ]

        data = {
            "id":             receipt.id,
            "receiptNo":      receipt.receipt_no,
            "receiptUuid":    receipt.receipt_uuid,
            "entryDate":      _fmt_date(receipt.entry_date),
            "projectCode":    receipt.project_code,
            "paymentMode":    receipt.payment_mode,
            "cashAcId":       receipt.cash_ac_id,
            "cashAcCode":     receipt.cash_account.bank_code           if receipt.cash_account else None,
            "cashAcName":     receipt.cash_account.bank_name or receipt.cash_account.bank_holder_name if receipt.cash_account else None,
            "cashAcNo":       receipt.cash_account.bank_account_number if receipt.cash_account else None,
            "bankAcId":       receipt.bank_ac_id,
            "bankCode":       receipt.bank_account.bank_code           if receipt.bank_account else None,
            "bankAcName":     receipt.bank_account.bank_name or receipt.bank_account.bank_holder_name if receipt.bank_account else None,
            "bankAcNo":       receipt.bank_account.bank_account_number if receipt.bank_account else None,
            "utrVoucherNo":   receipt.utr_voucher_no,
            "paymentRemarks": receipt.payment_remarks,
            "totalAmount":    float(receipt.total_amount or 0),
            "fundHeadId":     receipt.fund_head_id,
            "fundHead":       receipt.fund_head.path() if receipt.fund_head else None,
            "fundHeadSplit":  fund_split_payload(receipt),   # [{headId, path, amount, isLoanRepayment}]
            "loanRepaid":     float(sum(p.amount for p in existing_repayments(receipt))),
            "createdBy":      receipt.creator.username if receipt.creator else None,
            "createdAt":      _fmt_date(receipt.created_at),
            "billings":       billings,
            "bankTransaction": _bank_line_payload(receipt),
        }

        return res("Sale receipt details fetched", data, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 5. EDIT
# ══════════════════════════════════════════════════════════════════

def edit_sale_receipt(receipt_id, data, user_id):
    try:
        receipt = SaleReceiptMaster.query.get(receipt_id)
        if not receipt:
            return res("Sale receipt not found", [], 404)

        fields = [
            ("paymentMode",    "payment_mode"),
            ("cashAcId",       "cash_ac_id"),
            ("bankAcId",       "bank_ac_id"),
            ("utrVoucherNo",   "utr_voucher_no"),
            ("paymentRemarks", "payment_remarks"),
        ]
        new = {attr: data.get(key) or None for key, attr in fields if data.get(key) is not None}
        new_total = (Decimal(str(data.get("totalAmount") or 0)) if data.get("totalAmount") is not None
                     else receipt.total_amount)
        # Money already matched to invoices sits in the ledger on this account: moving
        # the receipt to another account (or below that amount) would leave it there.
        from app.modules.finance.sale_receipt_billing.open_amounts import allocated_on_receipt
        allocated = allocated_on_receipt(receipt.id)
        if allocated > 0:
            before = _receipt_bank(receipt)
            later = _receipt_bank(SimpleNamespace(**{a: new.get(a, getattr(receipt, a))
                                                     for a in ("payment_mode", "cash_ac_id", "bank_ac_id")}))
            if (int(before) if before else None) != (int(later) if later else None):
                return res(f"₹{allocated:,.2f} of this receipt is already matched to invoices on this account. "
                           "Cancel those receipt billings first, then change the bank / cash account.", [], 400)
            if Decimal(str(new_total or 0)) < allocated:
                return res(f"The amount can't be less than ₹{allocated:,.2f}, which is already matched to invoices",
                           [], 400)
        # loan repayments follow the amount / account; settle them before the receipt itself changes
        after = SimpleNamespace(**{a: new.get(a, getattr(receipt, a)) for a in ("payment_mode", "cash_ac_id", "bank_ac_id")})
        new_bank = _receipt_bank(after)
        repayments, _ = repayments_for_edit(receipt, int(new_bank) if new_bank else None, new_total,
                                            user_id, write=True)

        with db.session.no_autoflush:
            for attr, value in new.items():
                setattr(receipt, attr, value)
            receipt.total_amount = new_total
            if data.get("entryDate"):
                receipt.entry_date = parse_entry_date(data["entryDate"])
            receipt.updated_by = user_id
            receipt.updated_at = datetime.utcnow()
            apply_receipt_parts(receipt, data, repayments)
            problem = fund_problem_for(receipt)
        if problem:
            db.session.rollback()
            return res(problem, [], 400)
        db.session.flush()
        if _sync_bank_line(receipt, data, user_id, "Changed on receipt edit"):
            _reconcile_bank_line(receipt, user_id, "Receipt saved")
            set_receipt_date(receipt)
        post_repayments(receipt, repayments, user_id)
        db.session.commit()
        return res("Sale receipt updated", {"id": receipt.id, "receiptNo": receipt.receipt_no}, 200)

    except (FundHeadError, LinkError, ValueError) as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 6. DELETE
# ══════════════════════════════════════════════════════════════════

def delete_sale_receipt(receipt_id, user_id):
    try:
        receipt = locked(SaleReceiptMaster, receipt_id)
        if not receipt:
            return res("Sale receipt not found", [], 404)

        active = [b for b in receipt.billings if b.workflow_status not in ("Rejected", "Cancelled")]
        if active:
            return res("Cannot delete: receipt has active child billings", [], 400)

        cancel_repayments(receipt, user_id)      # loans this receipt repaid are owed again
        _release_bank_line(receipt, user_id, "Receipt deleted", force=True)
        db.session.delete(receipt)
        try:
            db.session.commit()
        except FundHeadError as e:      # money of this receipt already spent from its head
            db.session.rollback()
            return res(str(e), [], 400)

        from app.modules.delete_manager.service import auto_complete_check
        auto_complete_check("SALE_RECEIPT", receipt_id)

        return res("Sale receipt deleted", {}, 200)

    except FundHeadError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)

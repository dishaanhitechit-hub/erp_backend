from flask import Blueprint, request
from flask_jwt_extended import jwt_required, get_jwt_identity
from app.middleware.auth_middleware import login_required
from app.extensions import db

from .ledger_service import (
    get_general_ledger,
    get_trial_balance,
    get_profit_loss,
    get_balance_sheet_report,
    get_reconciliation,
    get_vendor_ledger_central,
    get_customer_ledger,
    get_bank_ledger,
    get_cc_ledger,
    get_day_book,
    get_voucher_register,
    get_outstanding_payables,
    get_outstanding_receivables,
    get_gst_summary,
    get_gst_reconciliation,
    get_gstr1,
    add_to_gstr1,
    remove_from_gstr1,
    get_project_summary,
    get_group_ledger,
    list_financial_years,
    create_financial_year,
    set_financial_year_lock,
)
from .breakdown_service import get_group_breakdown
from .historical_posting import run_historical_posting, get_posting_status
from .opening_balance_service import list_opening_balances, save_opening_balance, delete_opening_balance
from .cancellation_service import cancel_posted_document, get_cancellation_info
from .posting_engine import fix_gst_ledger_lines

accounting_bp = Blueprint("accounting", __name__)


# ── General Ledger ────────────────────────────────────────────────────────

@accounting_bp.route("/ledger", methods=["GET"])
@jwt_required()
def general_ledger():
    return get_general_ledger(request.args)


# ── Trial Balance ─────────────────────────────────────────────────────────

@accounting_bp.route("/trial-balance", methods=["GET"])
@jwt_required()
def trial_balance():
    return get_trial_balance(request.args)


# ── Profit & Loss ─────────────────────────────────────────────────────────

@accounting_bp.route("/profit-loss", methods=["GET"])
@jwt_required()
def profit_loss():
    return get_profit_loss(request.args)


# ── Balance Sheet ─────────────────────────────────────────────────────────

@accounting_bp.route("/balance-sheet", methods=["GET"])
@jwt_required()
def balance_sheet():
    return get_balance_sheet_report(request.args)


# ── Reconciliation ───────────────────────────────────────────────────

@accounting_bp.route("/reconciliation", methods=["GET"])
@jwt_required()
def reconciliation():
    return get_reconciliation(request.args)


# ── Vendor Ledger ─────────────────────────────────────────────────────────

@accounting_bp.route("/vendor-ledger", methods=["GET"])
@jwt_required()
def vendor_ledger():
    return get_vendor_ledger_central(request.args)


# ── Customer Ledger ───────────────────────────────────────────────────────

@accounting_bp.route("/customer-ledger", methods=["GET"])
@jwt_required()
def customer_ledger():
    return get_customer_ledger(request.args)


# ── Bank Ledger ───────────────────────────────────────────────────────────

@accounting_bp.route("/bank-ledger", methods=["GET"])
@jwt_required()
def bank_ledger():
    return get_bank_ledger(request.args)


# ── CC-Code Ledger ────────────────────────────────────────────────────────

@accounting_bp.route("/cc-ledger", methods=["GET"])
@jwt_required()
def cc_ledger():
    return get_cc_ledger(request.args)


# ── Day Book ──────────────────────────────────────────────────────────────

@accounting_bp.route("/day-book", methods=["GET"])
@jwt_required()
def day_book():
    return get_day_book(request.args)


# ── Voucher Register ──────────────────────────────────────────────────────

@accounting_bp.route("/voucher-register", methods=["GET"])
@jwt_required()
def voucher_register():
    return get_voucher_register(request.args)


# ── Outstanding Payables ──────────────────────────────────────────────────

@accounting_bp.route("/outstanding-payables", methods=["GET"])
@jwt_required()
def outstanding_payables():
    return get_outstanding_payables(request.args)


# ── Outstanding Receivables ───────────────────────────────────────────────

@accounting_bp.route("/outstanding-receivables", methods=["GET"])
@jwt_required()
def outstanding_receivables():
    return get_outstanding_receivables(request.args)


# ── GST Summary ───────────────────────────────────────────────────────────

@accounting_bp.route("/gst-summary", methods=["GET"])
@jwt_required()
def gst_summary():
    return get_gst_summary(request.args)


@accounting_bp.route("/gst-reconciliation", methods=["GET"])
@jwt_required()
def gst_reconciliation():
    return get_gst_reconciliation(request.args)


# ── GSTR-1 ────────────────────────────────────────────────────────────────

@accounting_bp.route("/gstr1", methods=["GET"])
@login_required
def gstr1():
    return get_gstr1(request.args, int(get_jwt_identity()))


@accounting_bp.route("/gstr1/add", methods=["POST"])
@login_required
def gstr1_add():
    return add_to_gstr1(request.get_json(silent=True) or {}, int(get_jwt_identity()))


@accounting_bp.route("/gstr1/remove", methods=["POST"])
@login_required
def gstr1_remove():
    return remove_from_gstr1(request.get_json(silent=True) or {}, int(get_jwt_identity()))


# ── Project Financial Summary ─────────────────────────────────────────────

@accounting_bp.route("/project-summary", methods=["GET"])
@jwt_required()
def project_summary():
    return get_project_summary(request.args)


# ── Group-wise Ledger ─────────────────────────────────────────────────────

@accounting_bp.route("/group-ledger", methods=["GET"])
@jwt_required()
def group_ledger():
    return get_group_ledger(request.args)


# ── Group Ledger breakdown: accounts + document types in a group ──────

@accounting_bp.route("/group-ledger/breakdown", methods=["GET"])
@jwt_required()
def group_ledger_breakdown():
    return get_group_breakdown(request.args)


# ── Financial Year ────────────────────────────────────────────────────────

@accounting_bp.route("/financial-year", methods=["GET"])
@jwt_required()
def financial_years():
    return list_financial_years()


@accounting_bp.route("/financial-year", methods=["POST"])
@jwt_required()
def create_fy():
    return create_financial_year(request.json, int(get_jwt_identity()))


@accounting_bp.route("/financial-year/<int:fy_id>/lock", methods=["PUT"])
@jwt_required()
def lock_fy(fy_id):
    return set_financial_year_lock(fy_id, request.get_json(silent=True) or {})


# ── Historical Posting ────────────────────────────────────────────────────

@accounting_bp.route("/historical-posting", methods=["POST"])
@jwt_required()
def historical_posting():
    try:
        return run_historical_posting(int(get_jwt_identity()), request.json or {})
    except Exception as e:
        import traceback
        traceback.print_exc()
        return {"message": f"Historical posting failed: {str(e)}"}, 500


@accounting_bp.route("/posting-audit", methods=["GET"])
@jwt_required()
def posting_audit():
    """Read-only accounting health check & reconciliation."""
    try:
        from .audit_service import get_posting_audit
        return get_posting_audit(request.args)
    except Exception as e:
        import traceback
        traceback.print_exc()
        db.session.rollback()
        return {"message": f"Posting audit failed: {str(e)}"}, 500


@accounting_bp.route("/posting-status", methods=["GET"])
@jwt_required()
def posting_status():
    try:
        return get_posting_status()
    except Exception as e:
        import traceback
        traceback.print_exc()
        return {"message": f"Posting status failed: {str(e)}"}, 500


# ── Opening Balances ─────────────────────────────────────────────────────

@accounting_bp.route("/opening-balance", methods=["GET"])
@jwt_required()
def opening_balances():
    return list_opening_balances(request.args)


@accounting_bp.route("/opening-balance", methods=["POST"])
@jwt_required()
def create_opening_balance():
    return save_opening_balance(request.json, int(get_jwt_identity()))


@accounting_bp.route("/opening-balance/<int:posting_id>", methods=["DELETE"])
@jwt_required()
def remove_opening_balance(posting_id):
    return delete_opening_balance(posting_id, int(get_jwt_identity()))



# ── Cancellation / Reversal ──────────────────────────────────────────────

@accounting_bp.route("/cancel", methods=["POST"])
@login_required          # sets g.current_user (role) for the admin / final-approver check
def cancel_document():
    body = request.get_json(silent=True) or {}
    source_type = body.get("source_type")
    source_id = body.get("source_id")
    reason = body.get("reason")
    if not source_type or not source_id:
        return {"message": "source_type and source_id are required"}, 400
    result, status = cancel_posted_document(source_type, int(source_id), int(get_jwt_identity()), reason)
    return result, status


@accounting_bp.route("/cancellation-status", methods=["GET"])
@jwt_required()
def cancellation_status():
    source_type = request.args.get("source_type")
    source_id = request.args.get("source_id")
    if not source_type or not source_id:
        return {"message": "source_type and source_id are required"}, 400
    result, status = get_cancellation_info(source_type, int(source_id))
    return result, status


# ── Stock Balance ───────────────────────────────────────────────────
@accounting_bp.route("/stock-balance", methods=["GET"])
@jwt_required()
def stock_balance():
    try:
        from .stock_ledger_service import get_stock_balance
        item_id = request.args.get("item_id")
        project_code = request.args.get("project_code")
        location_id = request.args.get("location_id")
        if not item_id:
            return {"message": "item_id is required"}, 400
        qty, value, wac = get_stock_balance(
            int(item_id), project_code, location_id
        )
        return {
            "message": "OK",
            "data": {
                "runningQty": float(qty),
                "runningValue": float(value),
                "wacRate": float(wac),
            },
        }, 200
    except Exception as e:
        return {"message": str(e)}, 500


@accounting_bp.route("/stock-summary", methods=["GET"])
@jwt_required()
def stock_summary():
    """Aggregate stock balances by project, optionally filtered by project_code."""
    try:
        from app.models.stockLedger import StockLedger
        from sqlalchemy import func as sqlfunc
        project_code = request.args.get("project_code")

        sub = (
            db.session.query(
                StockLedger.item_id,
                StockLedger.item_code,
                StockLedger.project_code,
                StockLedger.location_id,
                sqlfunc.max(StockLedger.id).label("max_id"),
            )
            .filter(StockLedger.is_reversal == False)
            .group_by(
                StockLedger.item_id,
                StockLedger.item_code,
                StockLedger.project_code,
                StockLedger.location_id,
            )
        )
        if project_code:
            sub = sub.filter(StockLedger.project_code == project_code)
        sub = sub.subquery()

        rows = (
            db.session.query(
                StockLedger.item_id,
                StockLedger.item_code,
                StockLedger.project_code,
                StockLedger.location_id,
                StockLedger.running_qty,
                StockLedger.running_value,
            )
            .join(sub, StockLedger.id == sub.c.max_id)
            .all()
        )

        items = []
        for r in rows:
            rq = float(r.running_qty or 0)
            rv = float(r.running_value or 0)
            wac = round(rv / rq, 2) if rq > 0 else 0
            items.append({
                "itemId": r.item_id,
                "itemCode": r.item_code,
                "projectCode": r.project_code,
                "locationId": r.location_id,
                "runningQty": rq,
                "runningValue": rv,
                "wacRate": wac,
            })
        return {"message": "OK", "data": items}, 200
    except Exception as e:
        return {"message": str(e)}, 500


# ── GST Fix ──────────────────────────────────────────────────────────────

@accounting_bp.route("/fix-gst-lines", methods=["POST"])
@jwt_required()
def fix_gst():
    try:
        result = fix_gst_ledger_lines()
        return {"message": f"Fixed {result['fixed']} GST ledger lines", "data": [result]}, 200
    except Exception as e:
        import traceback
        traceback.print_exc()
        return {"message": f"GST fix failed: {str(e)}"}, 500

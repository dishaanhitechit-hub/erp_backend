from flask import Blueprint, g, request

from app.middleware.auth_middleware import login_required

from . import service as S

fund_head_bp = Blueprint("fund_head", __name__)


def _uid():
    return g.current_user.get("id") if hasattr(g, "current_user") else None


def _body():
    return request.get_json(silent=True) or {}


# ── Heads ─────────────────────────────────────────────────────────
@fund_head_bp.route("/tree", methods=["GET"])
@login_required
def api_tree():
    """?projectCode= (that project's balances; none = all projects)&bankCashId= (that account's money; none = all accounts)&includeShared=true&includeInactive=false&amount= (amount → canUse per head)
    &sourceType=sale_receipt|bill_payment&sourceId= (saved document → `before` = available without it)."""
    return S.get_head_tree(request.args.to_dict())


@fund_head_bp.route("/breakdown", methods=["GET"])
@login_required
def api_breakdown():
    """?projectCode= (none = all projects) — head × account × project balances and open loans"""
    return S.get_breakdown(request.args.to_dict())


@fund_head_bp.route("/create", methods=["POST"])
@login_required
def api_create_head():
    return S.create_head(_body(), _uid())


@fund_head_bp.route("/edit/<int:head_id>", methods=["PUT"])
@login_required
def api_edit_head(head_id):
    return S.edit_head(head_id, _body(), _uid())


@fund_head_bp.route("/reorder", methods=["POST"])
@login_required
def api_reorder_heads():
    """{ projectCode, ids: [sibling ids in the new order] } — drag & drop position, kept for everyone."""
    return S.reorder_heads(_body(), _uid())


@fund_head_bp.route("/delete/<int:head_id>", methods=["DELETE"])
@login_required
def api_delete_head(head_id):
    return S.delete_head(head_id, _uid(), request.args.get("projectCode") or _body().get("projectCode") or "")


@fund_head_bp.route("/<int:head_id>/statement", methods=["GET"])
@login_required
def api_statement(head_id):
    return S.get_head_statement(head_id, request.args.to_dict())


@fund_head_bp.route("/loans", methods=["GET"])
@login_required
def api_loans():
    return S.get_loans(request.args.to_dict())


@fund_head_bp.route("/lenders", methods=["GET"])
@login_required
def api_lenders():
    """?projectCode&headId (the borrowing head)&bankCashId — heads with money, own project first, then other projects"""
    return S.get_lenders(request.args.to_dict())


# ── Percentage split of receipts (per project + account) ──────────
@fund_head_bp.route("/percentages", methods=["GET"])
@login_required
def api_percentages_get():
    return S.get_percentages(request.args.to_dict())


@fund_head_bp.route("/percentages", methods=["PUT"])
@login_required
def api_percentages_put():
    """{ projectCode, bankCashId, rows: [{headId, percent}] } — adds up to 100, [] removes it"""
    return S.save_percentages(_body(), _uid())


@fund_head_bp.route("/receipt-plan", methods=["GET"])
@login_required
def api_receipt_plan():
    """?projectCode&bankCashId&amount[&receiptId] — loans repaid first, then the default split of the rest"""
    return S.get_receipt_plan(request.args.to_dict())


# ── Transfers (loan / repayment / transfer) ───────────────────────
@fund_head_bp.route("/transfer/create", methods=["POST"])
@login_required
def api_transfer_create():
    return S.create_transfer(_body(), _uid())


@fund_head_bp.route("/transfer/list", methods=["GET"])
@login_required
def api_transfer_list():
    return S.list_transfers(request.args.to_dict(), _uid())


@fund_head_bp.route("/transfer/<int:transfer_id>", methods=["GET"])
@login_required
def api_transfer_get(transfer_id):
    return S.get_transfer(transfer_id)


@fund_head_bp.route("/transfer/edit/<int:transfer_id>", methods=["PUT"])
@login_required
def api_transfer_edit(transfer_id):
    return S.edit_transfer(transfer_id, _body(), _uid())


@fund_head_bp.route("/transfer/submit/<int:transfer_id>", methods=["POST"])
@login_required
def api_transfer_submit(transfer_id):
    return S.submit_transfer(transfer_id, _uid())


@fund_head_bp.route("/transfer/approve/<int:transfer_id>", methods=["POST"])
@login_required
def api_transfer_approve(transfer_id):
    return S.approve_transfer(transfer_id, _uid(), _body().get("comments"))


@fund_head_bp.route("/transfer/reback/<int:transfer_id>", methods=["POST"])
@login_required
def api_transfer_reback(transfer_id):
    return S.reback_transfer(transfer_id, _uid(), _body().get("comments"))


@fund_head_bp.route("/transfer/reject/<int:transfer_id>", methods=["POST"])
@login_required
def api_transfer_reject(transfer_id):
    return S.reject_transfer(transfer_id, _uid(), _body().get("comments"))


@fund_head_bp.route("/transfer/delete/<int:transfer_id>", methods=["DELETE"])
@login_required
def api_transfer_delete(transfer_id):
    return S.delete_transfer(transfer_id, _uid())


@fund_head_bp.route("/transfer/<int:transfer_id>/history", methods=["GET"])
@login_required
def api_transfer_history(transfer_id):
    return S.transfer_history(transfer_id)


@fund_head_bp.route("/transfer/my-approval-status/<int:transfer_id>", methods=["GET"])
@fund_head_bp.route("/transfer/<int:transfer_id>/my-approval-status", methods=["GET"])
@login_required
def api_transfer_my_status(transfer_id):
    return S.transfer_my_approval_status(transfer_id, _uid())


# ── Manual balance adjustments ────────────────────────────────────
@fund_head_bp.route("/adjustment/create", methods=["POST"])
@login_required
def api_adjustment_create():
    """{ projectCode, headId, direction IN|OUT, amount, reason } or { projectCode, headId, setAvailable, reason }; + bankCashId for a shared head"""
    return S.create_adjustment(_body(), _uid())


@fund_head_bp.route("/adjustment/list", methods=["GET"])
@login_required
def api_adjustment_list():
    return S.list_adjustments(request.args.to_dict())


@fund_head_bp.route("/adjustment/delete/<int:adjustment_id>", methods=["DELETE", "POST"])
@login_required
def api_adjustment_delete(adjustment_id):
    """Reverses the adjustment (kept for audit). Body / query: reason."""
    body = _body() or {}
    body.setdefault("reason", request.args.get("reason"))
    return S.delete_adjustment(adjustment_id, body, _uid())


# ── Switch + change head on a submitted / approved document ───────
@fund_head_bp.route("/settings", methods=["GET"])
@login_required
def api_settings_get():
    return S.get_settings()


@fund_head_bp.route("/settings", methods=["PUT"])
@login_required
def api_settings_put():
    """{ changeHeadAfterSubmit: bool } — admin / super admin"""
    return S.update_settings(_body(), _uid())


@fund_head_bp.route("/change-head", methods=["POST"])
@login_required
def api_change_head():
    """{ sourceType: bill_payment | sale_receipt, sourceId, fundHeadId, reason? }"""
    return S.change_document_head(_body(), _uid())

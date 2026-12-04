from flask import Blueprint, g, request

from app.extensions import db
from app.middleware.auth_middleware import login_required
from app.response import res
from app.modules.finance.bank_api import payout_service as ps
from app.modules.finance.bank_api import statement_service as ss

bank_api_bp = Blueprint("bank_api", __name__)


def _uid():
    return g.current_user.get("id") if hasattr(g, "current_user") else None


def _run(fn, ok_msg):
    try:
        return res(ok_msg, fn(), 200)
    except ps.PayoutError as e:
        db.session.rollback()
        return res(str(e), [], e.status)
    except Exception as e:
        db.session.rollback()
        ps.log.exception("Bank API route failed")
        return res(f"Bank API error: {str(e).splitlines()[0][:200] if str(e) else type(e).__name__}", [], 500)


def _view(project_code):
    if not ps.has_page_permission(_uid(), project_code, "VIEW"):
        raise ps.PayoutError(f"You do not have Bank Payouts permission in project {project_code}", 403)


# can this approved Bill Payment be released? ?txnType → problems[], suggested mode, payee (masked), past attempts
@bank_api_bp.route("/payouts/release-check/<int:receipt_id>", methods=["GET"])
@login_required
def api_release_check(receipt_id):
    return _run(lambda: ps.release_check(receipt_id, _uid(), request.args.get("txnType")), "Release check")


# send the money: { txnType? }
@bank_api_bp.route("/payouts/release/<int:receipt_id>", methods=["POST"])
@login_required
def api_release(receipt_id):
    return _run(lambda: ps.release(receipt_id, _uid(), request.get_json(silent=True) or {}), "Released to the bank")


# ?status=A,B&projectCode&billPaymentId&needsAttention=1
@bank_api_bp.route("/payouts", methods=["GET"])
@login_required
def api_list_payouts():
    def go():
        args = request.args.to_dict()
        rows = ps.list_payouts(args)
        if not ps._is_super_admin(_uid()):
            codes = {r["projectCode"] for r in rows}
            ok = {c for c in codes if ps.has_page_permission(_uid(), c, "VIEW")}
            rows = [r for r in rows if r["projectCode"] in ok]
        return rows
    return _run(go, "Bank payouts fetched")


@bank_api_bp.route("/payouts/for-payment/<int:receipt_id>", methods=["GET"])
@login_required
def api_payouts_for_payment(receipt_id):
    def go():
        rows = ps.list_payouts({"billPaymentId": receipt_id})
        if rows:
            _view(rows[0]["projectCode"])
        return rows
    return _run(go, "Bank payouts fetched")


@bank_api_bp.route("/payouts/<int:payout_id>", methods=["GET"])
@login_required
def api_get_payout(payout_id):
    def go():
        out = ps.get_payout(payout_id)
        _view(out["projectCode"])
        return out
    return _run(go, "Bank payout fetched")


@bank_api_bp.route("/payouts/<int:payout_id>/check-status", methods=["POST"])
@login_required
def api_check_status(payout_id):
    def go():
        p = ps.BankPayout.query.get(payout_id)
        if not p:
            raise ps.PayoutError("Payout not found", 404)
        _view(p.project_code)
        return ps.check_status(payout_id, _uid())
    return _run(go, "Status checked with the bank")


@bank_api_bp.route("/payouts/<int:payout_id>/resend", methods=["POST"])
@login_required
def api_resend(payout_id):
    return _run(lambda: ps.resend(payout_id, _uid()), "Resent to the bank")


# { bankCashId, fromDate: DD-MM-YYYY, toDate: DD-MM-YYYY }
@bank_api_bp.route("/statement/fetch", methods=["POST"])
@login_required
def api_fetch_statement():
    def go():
        d = request.get_json(silent=True) or {}
        try:
            acc_id = int(d.get("bankCashId"))
        except (TypeError, ValueError):
            raise ps.PayoutError("bankCashId is required")
        if not d.get("fromDate") or not d.get("toDate"):
            raise ps.PayoutError("fromDate and toDate are required (DD-MM-YYYY)")
        try:
            return ss.fetch_statement(acc_id, d["fromDate"], d["toDate"], _uid())
        except ValueError:
            raise ps.PayoutError("Dates must be DD-MM-YYYY")
    return _run(go, "Statement fetched")


@bank_api_bp.route("/balance/<int:bank_cash_id>", methods=["GET"])
@login_required
def api_balance(bank_cash_id):
    return _run(lambda: ss.balance(bank_cash_id, _uid()), "Balance fetched")

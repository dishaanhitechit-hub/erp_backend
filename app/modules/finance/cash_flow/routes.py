from flask import Blueprint, g, request

from app.middleware.auth_middleware import login_required

from . import service as S

cash_flow_bp = Blueprint("cash_flow", __name__)


def _user():
    return g.current_user if hasattr(g, "current_user") else {}


@cash_flow_bp.route("", methods=["GET"])
@cash_flow_bp.route("/", methods=["GET"])
@login_required
def api_cash_flow():
    """?month=YYYY-MM&projectCode=(blank = all projects)&statuses=approved|submitted|all"""
    return S.get_cash_flow(request.args.to_dict(), _user())


@cash_flow_bp.route("/weeks", methods=["POST"])
@login_required
def api_save_weeks():
    """{month, projectCode?, weeks: [{start, end}, ...]} — W1..W5 in order."""
    return S.save_weeks(request.get_json(silent=True) or {}, _user())


@cash_flow_bp.route("/weeks/reset", methods=["POST"])
@login_required
def api_reset_weeks():
    """{month, projectCode?} — back to the company / default ranges."""
    return S.reset_weeks(request.get_json(silent=True) or {}, _user())


@cash_flow_bp.route("/inputs", methods=["POST"])
@login_required
def api_save_inputs():
    """{projectCode?, changes: [{month, weekNo, field, amount}]} — amount null = back to the system figure."""
    return S.save_inputs(request.get_json(silent=True) or {}, _user())

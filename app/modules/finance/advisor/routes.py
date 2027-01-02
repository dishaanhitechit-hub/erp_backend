"""Financial Advisor: /finance/advisor. Reads saved results; opening a page never runs a rule or the AI."""
from flask import Blueprint, g, request

from app.middleware.auth_middleware import login_required
from app.modules.finance.advisor import service

advisor_bp = Blueprint("finance_advisor", __name__)


@advisor_bp.route("/critical", methods=["GET"])
@login_required
def critical():
    return service.critical(g.current_user["id"])


@advisor_bp.route("/overview", methods=["GET"])
@login_required
def overview():
    return service.overview(g.current_user["id"])


@advisor_bp.route("/alerts/<int:alert_id>/acknowledge", methods=["POST"])
@login_required
def acknowledge(alert_id):
    return service.close_alert(g.current_user["id"], alert_id, "acknowledged", (request.get_json(silent=True) or {}).get("note"))


@advisor_bp.route("/alerts/<int:alert_id>/resolve", methods=["POST"])
@login_required
def resolve(alert_id):
    return service.close_alert(g.current_user["id"], alert_id, "resolved", (request.get_json(silent=True) or {}).get("note"))


@advisor_bp.route("/run", methods=["POST"])
@login_required
def run():
    return service.run_checks(g.current_user["id"])


@advisor_bp.route("/analyse", methods=["POST"])
@login_required
def analyse():
    return service.analyse(g.current_user["id"])


@advisor_bp.route("/settings", methods=["PUT"])
@login_required
def save_settings():
    return service.save_settings(g.current_user["id"], request.get_json(silent=True))

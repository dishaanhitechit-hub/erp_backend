import hashlib

from flask import g, request, jsonify
from flask_jwt_extended import get_jwt_identity, jwt_required
from . import ai_bp
from .finance_ask import ask
from .gstr2b import match
from . import gateway, usage, usage_report
from .sarvam import AiError
from app.extensions import db
from app.middleware.auth_middleware import login_required
from app.response import res
from sqlalchemy import text


# ── Ask Finance (Sarvam) ─────────────────────────────────────────────────────

@ai_bp.route("/finance/ask", methods=["POST"])
@login_required
def finance_ask():
    """Body: { "question": "ABC Traders purchase bills last month" } — see finance_ask.py"""
    data = request.get_json(silent=True) or {}
    try:
        return res("ok", ask(data.get("question"), g.current_user["id"]))
    except AiError as exc:
        return res(str(exc), [], exc.code)


@ai_bp.route("/finance/gstr2b", methods=["POST"])
@login_required
def finance_gstr2b():
    """Body: { "b2b": [[cell, …], …] } — the rows of the B2B sheet of a GSTR-2B Excel, see gstr2b.py"""
    data = request.get_json(silent=True) or {}
    try:
        return res("ok", match(data.get("b2b"), g.current_user["id"]))
    except AiError as exc:
        return res(str(exc), [], exc.code)


# ── Project Budget Insights ───────────────────────────────────────────────────

INSIGHT = {"type": "object", "properties": {"insight": {"type": "string", "description": "The bullet points, one per line"}},
           "required": ["insight"], "additionalProperties": False}


@ai_bp.route("/insights/project", methods=["POST"])
@jwt_required()
def project_budget_insights():
    """
    Body: { "project_code": "..." }
    Compares approved budget vs actual purchase spend per CC code.
    The AI flags overruns, high burn rates, and gives warnings.
    """
    data = request.get_json(silent=True) or {}
    project_code = data.get("project_code", "")

    if not project_code:
        return jsonify({"error": "project_code is required"}), 400
    user_id = int(get_jwt_identity())
    from app.modules.traceability.access import TraceAccess
    if not TraceAccess(user_id).can_view(("budget_master",), [project_code]):
        return jsonify({"error": "You do not have permission for the budget of this project",
                        "message": "You do not have permission for the budget of this project"}), 403

    # Approved budget for this project (latest approved budget)
    budget_row = db.session.execute(
        text("""
            SELECT bm.id, bm.budget_no, bm.budget_date,
                   bm.order_value_excl_gst, bm.grand_total, bm.workflow_status
            FROM budget_master bm
            WHERE bm.project_code = :pc
              AND bm.status = 'Active'
            ORDER BY bm.budget_date DESC
            LIMIT 1
        """),
        {"pc": project_code},
    ).fetchone()

    if not budget_row:
        return jsonify({"error": "No approved budget found for this project"}), 404

    budget_id = budget_row[0]

    # Budget items (planned cost per item)
    budget_items = db.session.execute(
        text("""
            SELECT item_name, unit, order_qty, rate, initial_amount, total_cost
            FROM budget_items
            WHERE budget_id = :bid
            ORDER BY sl_no
        """),
        {"bid": budget_id},
    ).fetchall()

    # Actual purchase spend per CC code for this project
    actual_spend = db.session.execute(
        text("""
            SELECT pbi.cc_code, pbi.cc_name,
                   COUNT(DISTINCT pbm.id) AS bill_count,
                   SUM(pbi.basic_amount)  AS actual_amount
            FROM purchase_bill_items pbi
            JOIN purchase_bill_master pbm ON pbm.id = pbi.purchase_bill_id
            WHERE pbm.project_code = :pc
              AND pbm.status = 'Active'
            GROUP BY pbi.cc_code, pbi.cc_name
            ORDER BY actual_amount DESC
        """),
        {"pc": project_code},
    ).fetchall()

    # Actual sale revenue for this project
    sale_revenue = db.session.execute(
        text("""
            SELECT SUM(total_invoice_amount) AS total_revenue, COUNT(*) AS bill_count
            FROM sale_bill_master
            WHERE project_code = :pc AND status = 'Active'
        """),
        {"pc": project_code},
    ).fetchone()

    budget_summary = {
        "budget_no":            budget_row[1],
        "budget_date":          str(budget_row[2]),
        "order_value_excl_gst": float(budget_row[3] or 0),
        "grand_total_budget":   float(budget_row[4] or 0),
        "workflow_status":      budget_row[5],
    }
    planned_items = [
        {
            "item": r[0], "unit": r[1],
            "qty": float(r[2] or 0), "rate": float(r[3] or 0),
            "planned_amount": float(r[4] or 0), "total_cost": float(r[5] or 0),
        }
        for r in budget_items
    ]
    actuals = [
        {
            "cc_code": r[0], "cc_name": r[1],
            "bills": r[2], "actual_spent": float(r[3] or 0),
        }
        for r in actual_spend
    ]
    total_actual_spend = sum(a["actual_spent"] for a in actuals)
    total_revenue      = float(sale_revenue[0] or 0) if sale_revenue else 0
    burn_pct = round(
        (total_actual_spend / budget_summary["grand_total_budget"] * 100), 1
    ) if budget_summary["grand_total_budget"] else 0

    system_prompt = (
        "You are a project financial controller for a construction/engineering ERP. "
        "Analyze the project's budget vs actual spend. "
        "Flag any CC code where actual spend has exceeded or is close to (>80%) planned cost. "
        "Calculate gross margin (revenue - spend). "
        "Give 3-4 bullet-point warnings or recommendations. Be concise and direct."
    )
    user_message = (
        f"Budget summary: {budget_summary}\n"
        f"Total actual purchase spend: ₹{total_actual_spend:,.2f} ({burn_pct}% of budget)\n"
        f"Total sale revenue billed: ₹{total_revenue:,.2f}\n\n"
        f"Planned budget items:\n{planned_items}\n\n"
        f"Actual spend by CC code:\n{actuals}\n\n"
        "Give budget health analysis, flag overruns, and suggest actions."
    )

    # the page asks when it opens: as long as the figures are the same, the saved answer is used and nothing is paid
    try:
        insight = gateway.ask(
            gateway.Task(feature="project_budget_insight", system=system_prompt, schema=INSIGHT, max_tokens=1500), text=user_message,
            user_id=user_id, module="project_management", project_code=project_code,
            cache_key=hashlib.sha256(user_message.encode()).hexdigest()).data["insight"]
    except AiError as exc:
        return jsonify({"error": str(exc), "message": str(exc)}), exc.code
    return jsonify({
        "project_code":       project_code,
        "budget_summary":     budget_summary,
        "total_actual_spend": total_actual_spend,
        "total_revenue":      total_revenue,
        "burn_percentage":    burn_pct,
        "actual_by_cc":       actuals,
        "insight":            insight,
    }), 200


# ── AI usage, cost and limits (admins) ───────────────────────────────────────

def _admin(fn, *args):
    from app.middleware.role_middleware import role_of
    if role_of(g.current_user["id"]) not in ("admin", "super_admin"):
        return res("Only an admin can see the AI usage", [], 403)
    try:
        return res("ok", fn(*args))
    except ValueError as exc:
        return res(str(exc), [], 400)


@ai_bp.route("/usage/overview", methods=["GET"])
@login_required
def usage_overview():
    """?month=2027-01 — totals by user, module, organisation, project and model; budget; settings"""
    return _admin(usage_report.overview, request.args.get("month"))


@ai_bp.route("/usage/requests", methods=["GET"])
@login_required
def usage_requests():
    """?month &page &userId &module &status — every request, the newest first"""
    return _admin(usage_report.requests, request.args)


@ai_bp.route("/usage/suggestions", methods=["GET"])
@login_required
def usage_suggestions():
    """?month &page &decision — what the AI layer proposed and what the users saved"""
    return _admin(usage_report.suggestions, request.args)


@ai_bp.route("/usage/settings", methods=["PUT"])
@login_required
def usage_settings():
    return _admin(lambda: usage.save_settings(request.get_json(silent=True), g.current_user["id"]) and usage.describe_settings())

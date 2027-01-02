"""The admin page Settings > AI Usage: totals, every request, and what became of the suggestions."""
from datetime import timedelta

from sqlalchemy import func

from app.extensions import db
from app.models.aiUsage import AiSuggestion, AiUsage
from app.models.companies import Company
from app.models.project import Project
from app.models.user import User
from app.modules.ai import sarvam, usage

PER_PAGE = 50


def _span(month):
    try:
        start = usage.month_start(month or None)
    except ValueError:
        raise ValueError("Please give the month like 2027-01") from None
    local = start + usage.IST
    after = (local.replace(day=28) + timedelta(days=4)).replace(day=1) - usage.IST
    return start, after, f"{local:%Y-%m}"


def _sums():
    made = AiUsage.status != usage.SAVED
    return (func.count().filter(made), func.count().filter(AiUsage.status == usage.FAILED), func.count().filter(AiUsage.status == usage.SAVED),
            func.coalesce(func.sum(AiUsage.input_tokens), 0), func.coalesce(func.sum(AiUsage.cached_tokens), 0),
            func.coalesce(func.sum(AiUsage.output_tokens), 0), func.coalesce(func.sum(AiUsage.cost_inr), 0),
            func.coalesce(func.sum(AiUsage.pages), 0), func.count().filter(made, AiUsage.cost_inr.is_(None)))


def _row(values):
    calls, failed, saved, tokens_in, cached, out, cost, pages, unpriced = values
    return {"calls": calls, "failed": failed, "saved": saved, "inputTokens": int(tokens_in), "cachedTokens": int(cached), "outputTokens": int(out),
            "cost": round(float(cost), 2), "pages": int(pages), "unpriced": unpriced}


def overview(month=None):
    start, after, month = _span(month)
    inside = (AiUsage.created_at >= start, AiUsage.created_at < after)

    def by(key, name, *joins):
        q = db.session.query(name, *_sums()).select_from(AiUsage)
        for model, on in joins:
            q = q.outerjoin(model, on)
        rows = q.filter(*inside).group_by(key, name).order_by(func.coalesce(func.sum(AiUsage.cost_inr), 0).desc(), func.count().desc()).limit(100)
        return [{"name": n, **_row(rest)} for n, *rest in rows]

    decisions = dict(db.session.query(AiSuggestion.decision, func.count()).filter(AiSuggestion.created_at >= start, AiSuggestion.created_at < after)
                     .group_by(AiSuggestion.decision).all())
    return {
        "month": month, "total": _row(db.session.query(*_sums()).filter(*inside).one()), "budget": usage.budget_state(),
        "byUser": by(AiUsage.user_id, func.coalesce(User.username, "System"), (User, User.id == AiUsage.user_id)),
        "byModule": by(AiUsage.module, func.concat(func.coalesce(AiUsage.module, "other"), " · ", AiUsage.feature)),
        "byOrganisation": by(AiUsage.company_id, func.coalesce(Company.company_name, "Not assigned"), (Company, Company.id == AiUsage.company_id)),
        "byProject": by(AiUsage.project_code, func.coalesce(Project.project_name, AiUsage.project_code, "No project"), (Project, Project.project_code == AiUsage.project_code)),
        "byModel": by(AiUsage.model, AiUsage.model),
        "decisions": {k: decisions.get(k, 0) for k in ("accepted", "corrected", "discarded", "open")},
        "settings": usage.describe_settings(), "ready": sarvam.available(),
    }


def _page(q, args, order):
    try:
        page = max(1, int(args.get("page") or 1))
    except ValueError:
        page = 1
    return {"total": q.order_by(None).count(), "page": page, "perPage": PER_PAGE, "rows": q.order_by(order).offset((page - 1) * PER_PAGE).limit(PER_PAGE).all()}


def _time(value):
    return value.isoformat(timespec="seconds") + "Z" if value else None


def requests(args):
    start, after, _ = _span(args.get("month"))
    q = db.session.query(AiUsage, User.username).outerjoin(User, User.id == AiUsage.user_id).filter(AiUsage.created_at >= start, AiUsage.created_at < after)
    if args.get("status"):
        q = q.filter(AiUsage.status == args["status"])
    if args.get("module"):
        q = q.filter(AiUsage.module == args["module"])
    if (args.get("userId") or "").isdigit():
        q = q.filter(AiUsage.user_id == int(args["userId"]))
    out = _page(q, args, AiUsage.id.desc())
    out["rows"] = [{
        "id": u.id, "requestId": u.request_id, "at": _time(u.created_at), "user": name or "System", "module": u.module, "feature": u.feature,
        "project": u.project_code, "provider": u.provider, "model": u.model, "inputTokens": u.input_tokens, "cachedTokens": u.cached_tokens,
        "outputTokens": u.output_tokens, "pages": u.pages, "cost": float(u.cost_inr) if u.cost_inr is not None else None, "status": u.status, "error": u.error,
        "providerRef": u.provider_ref, "durationMs": u.duration_ms,
    } for u, name in out["rows"]]
    return out


def suggestions(args):
    start, after, _ = _span(args.get("month"))
    q = db.session.query(AiSuggestion, User.username).outerjoin(User, User.id == AiSuggestion.user_id).filter(
        AiSuggestion.created_at >= start, AiSuggestion.created_at < after)
    if args.get("decision"):
        q = q.filter(AiSuggestion.decision == args["decision"])
    out = _page(q, args, AiSuggestion.id.desc())
    out["rows"] = [{
        "id": s.id, "at": _time(s.created_at), "user": name, "module": s.module, "project": s.project_code, "file": s.file_name, "decision": s.decision,
        "decidedAt": _time(s.decided_at), "recordType": s.record_type, "recordId": s.record_id, "recordNo": s.record_no, "changes": s.changes or [],
        "doubtful": sum(1 for m in (s.document.get("marks") or {}).values() if m["level"] != "high"),
    } for s, name in out["rows"]]
    return out

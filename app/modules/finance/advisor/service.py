"""
What a user may see and do.

Page right "financial_advisor" in a project: its alerts and lists (EDIT: acknowledge and resolve).
Company-wide alerts, bank totals and the AI summary: admins, and users who hold the right in every project.
Limits and budgets: admins only.
"""
from datetime import datetime

from app.extensions import db
from app.models.finAdvisor import FinAlert
from app.models.project import Project
from app.models.user import User
from app.modules.finance.advisor import engine, insight, settings
from app.modules.traceability.access import TraceAccess
from app.response import res
from app.utils import runtime_store

PAGE = "financial_advisor"
CLOSED_SHOWN = 50


class Viewer:
    def __init__(self, user_id):
        self.user_id, self.access = user_id, TraceAccess(user_id)
        self.admin = self.access.is_global
        codes = self.access.projects_for_pages((PAGE,))
        self.codes = None if codes is None else set(codes)
        self.company = self.admin or (bool(self.codes) and self.codes >= {c for c, in db.session.query(Project.project_code)})

    @property
    def allowed(self):
        return self.admin or bool(self.codes)

    def sees(self, code):
        return self.company or (code is not None and code in self.codes)

    def may_edit(self, code):
        if self.admin:
            return True
        edits = lambda c: bool((self.access._perms(c) or {}).get(f"{PAGE}.EDIT"))  # noqa: E731
        return self.company and all(map(edits, self.codes)) if code is None else code in self.codes and edits(code)

    def may_edit_any(self):
        return self.admin or any(self.may_edit(c) for c in self.codes)


def _rank(a):
    return -engine.RANK[a.severity], a.status != "open", -float(a.amount)


def _public(a, names, users, viewer):
    return {"id": a.id, "rule": a.rule, "severity": a.severity, "title": a.title, "reason": a.reason, "action": a.action, "amount": float(a.amount),
            "projectCode": a.project_code, "project": names.get(a.project_code) or a.project_code or "Company", "confidence": a.confidence,
            "refs": a.refs or [], "status": a.status, "firstSeen": a.first_seen.isoformat() + "Z", "lastSeen": a.last_seen.isoformat() + "Z",
            "closedBy": users.get(a.closed_by) or (engine.SYSTEM if a.status == "resolved" else None),
            "closedAt": a.closed_at.isoformat() + "Z" if a.closed_at else None, "history": a.history or [], "canEdit": viewer.may_edit(a.project_code)}


def _rows(alerts, viewer):
    names = dict(db.session.query(Project.project_code, Project.project_name))
    ids = {a.closed_by for a in alerts if a.closed_by}
    users = dict(db.session.query(User.id, User.username).filter(User.id.in_(ids))) if ids else {}
    return [_public(a, names, users, viewer) for a in alerts]


def critical(user_id):
    """For the bar on every page: open critical alerts only. Small and quick, no rule and no AI runs here."""
    viewer = Viewer(user_id)
    if not viewer.allowed:
        return res("ok", {"allowed": False, "alerts": []})
    rows = [a for a in FinAlert.query.filter_by(status="open", severity="critical") if viewer.sees(a.project_code)]
    return res("ok", {"allowed": True, "alerts": _rows(sorted(rows, key=_rank), viewer)})


def overview(user_id):
    viewer = Viewer(user_id)
    if not viewer.allowed:
        return res("You do not have permission for the Financial Advisor", [], 403)
    live = FinAlert.query.filter(FinAlert.status != "resolved").all()
    closed = FinAlert.query.filter_by(status="resolved").order_by(FinAlert.closed_at.desc()).limit(CLOSED_SHOWN * 4).all()
    live = sorted((a for a in live if viewer.sees(a.project_code)), key=_rank)
    closed = [a for a in closed if viewer.sees(a.project_code)][:CLOSED_SHOWN]
    scan, limits = engine.last_scan(), settings.load()
    out = {"alerts": _rows(live, viewer), "resolved": _rows(closed, viewer), "company": viewer.company, "admin": viewer.admin,
           "canRun": viewer.may_edit_any(), "scan": _scan(scan, viewer), "advice": _advice(viewer), "aiOn": insight.enabled(limits)}
    if viewer.admin:
        out.update(settings=settings.describe(), budget=insight.budget(limits))
    return res("ok", out)


def _scan(scan, viewer):
    if scan is None:
        return None
    p = scan.payload
    mine = lambda rows: [r for r in rows or [] if viewer.sees(r["code"])]  # noqa: E731
    totals = mine(p.get("totals"))
    out = {"at": scan.created_at.isoformat() + "Z", "checkedAt": scan.checked_at.isoformat() + "Z", "failed": p.get("failed") or [], "leftOut": p.get("leftOut") or {},
           "cashDays": p.get("cashDays"), "payments": mine(p.get("payments")), "collections": mine(p.get("collections")), "margins": mine(p.get("margins")),
           "loans": [r for r in p.get("loans") or [] if viewer.sees(r["code"]) or viewer.sees(r["lenderCode"])],
           "totals": {k: round(sum(t[k] for t in totals), 2) for k in ("toPay", "late", "dueSoon", "toReceive", "lateReceive")}}
    if viewer.company:
        out.update(bank=p.get("bank"), banks=p.get("banks"))
        left = p.get("bank") or 0
        for r in out["payments"]:  # how far the money in the bank goes, in the order of the list
            if r["late"] < -(p.get("cashDays") or 0):
                r["advice"] = "Not due yet"
            elif r["amount"] <= left:
                r["advice"], left = "Pay now", left - r["amount"]
            else:
                r["advice"] = "Wait for money"
    return out


def _advice(viewer):
    row = insight.last_advice()
    if row is None:
        return None
    p = row.payload
    ids = {i for r in p["recommendations"] for i in r["alerts"]}
    alerts = {a.id: a for a in FinAlert.query.filter(FinAlert.id.in_(ids))} if ids else {}
    shown = []
    for r in p["recommendations"]:
        based = [alerts[i] for i in r["alerts"] if i in alerts]
        if based and all(viewer.sees(a.project_code) for a in based):
            shown.append({**r, "alerts": [{"id": a.id, "title": a.title, "status": a.status} for a in based]})
    if not viewer.company and not shown:
        return None
    return {"at": row.created_at.isoformat() + "Z", "checkedAt": row.checked_at.isoformat() + "Z", "model": row.model, "recommendations": shown,
            "summary": p["summary"] if viewer.company else None, "risks": p["risks"] if viewer.company else []}


def close_alert(user_id, alert_id, status, text):
    viewer = Viewer(user_id)
    alert = FinAlert.query.filter_by(id=alert_id).with_for_update().first()
    if alert is None or not viewer.sees(alert.project_code):
        return res("Alert not found", [], 404)
    if not viewer.may_edit(alert.project_code):
        return res("You can see this alert, but you need edit permission to close it", [], 403)
    text = str(text or "").strip()[:500] or None
    if status == "resolved" and not text:
        return res("Please write what was done", [], 400)
    if alert.status == "resolved" or (alert.status == status):
        return res(f"Somebody has already {alert.status} this alert", [], 409)
    user = db.session.get(User, user_id)
    engine.close(alert, status, user_id, user.username if user else "", text)
    return res("Saved", _rows([alert], viewer)[0])


def run_checks(user_id):
    if not Viewer(user_id).may_edit_any():
        return res("You need edit permission to run the checks", [], 403)
    if not runtime_store.hit_rate("finance_advisor_run", 6, 3600)[0]:
        return res("The checks ran several times in the last hour. They also run by themselves when something changes.", [], 429)
    if not engine.run_now():
        return res("The checks are running right now. Please look again in a minute.", [], 409)
    return overview(user_id)


def analyse(user_id):
    from app.modules.ai.sarvam import AiError
    if not Viewer(user_id).admin:
        return res("Only an admin can start the AI analysis", [], 403)
    if not runtime_store.hit_rate("finance_advisor_ai", 4, 3600)[0]:
        return res("The AI was asked several times in the last hour. Please try again later.", [], 429)
    before = datetime.utcnow()
    try:
        row = insight.analyse(user_id=user_id)
    except AiError as exc:
        return res(str(exc), [], exc.code)
    body, code = overview(user_id)
    body["message"] = "New advice is ready" if row.created_at >= before else "Nothing changed since the last analysis, so the saved advice is still right"
    return body, code


def save_settings(user_id, changes):
    if not Viewer(user_id).admin:
        return res("Only an admin can change the limits", [], 403)
    try:
        settings.save(changes, user_id)
    except ValueError as exc:
        return res(str(exc), [], 400)
    return res("Saved. The next check uses the new limits.", {"settings": settings.describe(), "budget": insight.budget(settings.load())})

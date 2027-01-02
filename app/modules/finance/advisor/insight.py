"""
AI advice on top of the alerts. Nothing waits for it: alerts and lists are complete without it.

When: once a day, and again for a new critical alert, at most every `ai_gap_hours`. Only from the
scheduled job or the "Analyse now" button, never when a page opens.
Not at all when: the data is the same as last time (the saved advice is used again), the token budget
of the day or month would be passed, or the AI is switched off.
What is sent: one batch with the worst alerts and a few totals. Names of parties, projects and banks go as
"Party 1" (see finance_think), document numbers are not sent.
"""
import hashlib
import json
import logging
import os
import re
from collections import Counter
from datetime import datetime, timedelta

from sqlalchemy import func

from app.extensions import db
from app.models.aiUsage import AiUsage
from app.models.finAdvisor import FinAlert, FinInsight
from app.modules.ai import finance_think
from app.modules.ai.sarvam import DEFAULT_MODEL, IST, AiError, ask_json
from app.modules.finance.advisor import settings
from app.modules.finance.advisor.engine import RANK, last_scan
from app.utils import runtime_store

log = logging.getLogger(__name__)

FEATURE = "finance_advisor"
ALERTS_SENT, EACH_RULE = 15, 4
MAX_ANSWER = 1500  # tokens

PROMPT = """You are the financial adviser of an Indian construction company. The ERP's own rules found the alerts below; the figures are final.
Give advice for the owner: what to do first, which bills to pay, whom to collect from, where money is lost, how to repay loans between projects.
Connect alerts that belong together. Use simple words and short sentences. Amounts are in INR: copy them exactly, never calculate or invent one.
The people decide; you only recommend. Never say that something was done. Say it when the figures are not enough.
Return only JSON:
{"summary": "2 to 4 sentences on the financial position",
 "recommendations": [{"title": "...", "why": "...", "steps": ["..."], "alerts": [numbers of the alerts it is based on], "confidence": 0 to 100}],
 "risks": ["what may go wrong in the next weeks"]}
At most 6 recommendations, the most important first, each with at most 4 steps. At most 4 risks."""


def open_alerts():
    """The worst ones, but not only of one kind: twenty late payments must not hide a price rise."""
    rows = FinAlert.query.filter(FinAlert.status != "resolved").all()
    rows.sort(key=lambda a: (-RANK[a.severity], a.status != "open", -float(a.amount)))
    count, out = Counter(), []
    for a in rows:
        count[a.rule] += 1
        if count[a.rule] <= EACH_RULE:
            out.append(a)
    return out[:ALERTS_SENT]


def _all_alerts():
    """{kind: [number, amount]} of every alert that is not resolved, also of those not sent one by one."""
    q = db.session.query(FinAlert.rule, func.count(), func.sum(FinAlert.amount)).filter(FinAlert.status != "resolved").group_by(FinAlert.rule)
    return {rule.replace("_", " "): {"alerts": n, "amount": float(amount)} for rule, n, amount in q.order_by(FinAlert.rule)}


def _facts(alerts, scan):
    p = scan.payload if scan else {}
    total = lambda key: round(sum(t[key] for t in p.get("totals", [])), 2)  # noqa: E731
    return {
        "alerts": [{"number": n, "severity": a.severity, "title": _no_numbers(a, a.title), "reason": _no_numbers(a, a.reason), "amount": float(a.amount)}
                   for n, a in enumerate(alerts, 1)],
        "all alerts by kind": _all_alerts(),
        "money": {"bank and cash": p.get("bank"), "to pay": total("toPay"), "to pay, already late": total("late"),
                  f"to pay within {p.get('cashDays')} days": total("dueSoon"), "to receive": total("toReceive"), "to receive, already late": total("lateReceive")},
        "pay first": [{k: r[k] for k in ("party", "project", "amount", "why")} for r in p.get("payments", [])[:6]],
        "collect first": [{k: r[k] for k in ("party", "project", "amount", "why")} for r in p.get("collections", [])[:6]],
        "weakest projects": [{k: m[k] for k in ("project", "income", "expense", "profit", "margin")} for m in p.get("margins", [])[:5]],
        "loans between projects": [{k: r[k] for k in ("borrower", "lender", "amount", "days")} for r in p.get("loans", [])[:5]],
    }


def _no_numbers(alert, text):
    """Document and bill numbers stay here."""
    for no in sorted({str(r["no"]) for r in alert.refs or [] if r.get("no")}, key=len, reverse=True):
        text = text.replace(no, "(document)")
    return re.sub(r"\((?!document)[^()₹%]*\d[^()₹%]*\)", "", text)


def _hash(alerts, scan):
    """Of what matters for the advice. Not of texts that change every day, such as "late by 31 days"."""
    p = scan.payload if scan else {}
    data = [[(a.id, a.severity, round(float(a.amount))) for a in alerts], round(p.get("bank") or 0), p.get("totals"),
            [(m["code"], m["profit"]) for m in p.get("margins", [])], [(r["code"], r["lenderCode"], r["amount"]) for r in p.get("loans", [])]]
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def last_advice():
    return FinInsight.query.filter_by(kind="advice").order_by(FinInsight.id.desc()).first()


# ── budget ───────────────────────────────────────────────────────

def tokens_used(since, feature=None):
    q = db.session.query(func.coalesce(func.sum(AiUsage.input_tokens + AiUsage.output_tokens), 0)).filter(AiUsage.created_at >= since)
    return int((q.filter(AiUsage.feature == feature) if feature else q).scalar())


def _starts():
    local = datetime.utcnow() + IST
    day = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return day - IST, day.replace(day=1) - IST


def budget(limits):
    day, month = _starts()
    return {"dayUsed": tokens_used(day, FEATURE), "dayLimit": limits["ai_daily_tokens"],
            "monthUsed": tokens_used(month, FEATURE), "monthLimit": limits["ai_monthly_tokens"],
            "allMonthUsed": tokens_used(month), "allMonthLimit": limits["ai_total_monthly_tokens"]}


def _fits(limits, need):
    b = budget(limits)
    return all(b[f"{k}Used"] + need <= b[f"{k}Limit"] for k in ("day", "month", "allMonth"))


# ── when ─────────────────────────────────────────────────────────

def enabled(limits):
    return bool(limits["ai_enabled"] and os.getenv("SARVAM_API_KEY"))


def analyse_if_due(limits):
    if not enabled(limits):
        return
    last, now = last_advice(), datetime.utcnow()
    day_start, _ = _starts()
    tried = last.checked_at if last else None
    daily = (now + IST).hour >= limits["ai_hour"] and (tried is None or tried < day_start)
    fresh = tried is None or FinAlert.query.filter(FinAlert.status == "open", FinAlert.severity == "critical", FinAlert.first_seen > tried).first()
    if daily or (fresh and (tried is None or now - tried >= timedelta(hours=limits["ai_gap_hours"]))):
        if not runtime_store.claim("finance_advisor_ai_try", 3600, owner="scheduler"):
            return  # the last try failed: not again and again every few minutes
        try:
            analyse(limits)
        except AiError as exc:
            log.info("Financial Advisor: no AI advice now: %s", exc)


def analyse(limits=None, user_id=None):
    """The advice for the present data: saved if it was made before, else one AI call. AiError says why there is none."""
    limits = limits or settings.load()
    if not enabled(limits):
        raise AiError("AI advice is switched off, or the Sarvam key is not set. Alerts work without it.", 503)
    alerts, scan = open_alerts(), last_scan()
    if scan is None:
        raise AiError("Please run the checks first", 400)
    data_hash, last = _hash(alerts, scan), last_advice()
    if last and last.input_hash == data_hash:
        last.checked_at = datetime.utcnow()
        db.session.commit()
        return last
    facts, real_names = finance_think._hide(_facts(alerts, scan))
    message = json.dumps(facts, ensure_ascii=False)
    if not _fits(limits, (len(PROMPT) + len(message)) // 3 + MAX_ANSWER):
        raise AiError("The token budget for AI advice is used up. Alerts work without it.", 429)
    kept = [{"id": a.id, "confidence": a.confidence} for a in alerts]  # the session is reset during the call
    said = ask_json(PROMPT, message, user_id, FEATURE, max_tokens=MAX_ANSWER, timeout=25)
    payload = _checked(said, message, real_names, kept)
    if payload is None:
        raise AiError("The AI gave no usable advice. Please try again later.", 502)
    used = AiUsage.query.filter_by(feature=FEATURE).order_by(AiUsage.id.desc()).first()
    row = FinInsight(kind="advice", input_hash=data_hash, payload=payload, model=os.getenv("SARVAM_MODEL") or DEFAULT_MODEL,
                     tokens=used.input_tokens + used.output_tokens if used else 0)
    db.session.add(row)
    db.session.commit()
    return row


def _checked(said, message, real_names, alerts):
    """Only texts whose figures are ours, and recommendations that name an alert they are based on."""
    if not isinstance(said, dict):
        return None
    known = finance_think._numbers(message)

    def text(value, size=600):
        if not isinstance(value, str) or not value.strip() or not finance_think._only_known(value, known):
            return None
        for alias, name in real_names:
            value = re.sub(rf"\b{alias}\b", lambda _, n=name: n, value)
        return value.strip()[:size]

    def texts(values, most):
        return [t for t in map(text, values[:most] if isinstance(values, list) else []) if t]

    out = []
    for r in said.get("recommendations") if isinstance(said.get("recommendations"), list) else []:
        if not isinstance(r, dict) or len(out) == 6:
            continue
        numbers = r.get("alerts") if isinstance(r.get("alerts"), list) else []
        based = [alerts[n - 1] for n in dict.fromkeys(n for n in numbers if type(n) is int) if 1 <= n <= len(alerts)]
        title, why = text(r.get("title"), 200), text(r.get("why"))
        if not based or not title:
            continue
        own = r.get("confidence")
        own = own if type(own) in (int, float) and 0 <= own <= 100 else 50
        out.append({"title": title, "why": why, "steps": texts(r.get("steps"), 4), "alerts": [a["id"] for a in based],
                    "confidence": round(min(own, max(a["confidence"] for a in based)))})  # never surer than the alerts behind it
    sentences = re.split(r"(?<=[.!?])\s+(?=\D)", said["summary"]) if isinstance(said.get("summary"), str) else []
    summary = " ".join(t for t in map(text, sentences) if t)
    return {"summary": summary, "recommendations": out, "risks": texts(said.get("risks"), 4)} if summary or out else None

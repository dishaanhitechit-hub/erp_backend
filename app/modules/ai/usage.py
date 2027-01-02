"""
Usage, cost and limits of every AI call. Used by gateway.py and sarvam.py.

Limits and prices: defaults here, changes by an admin in app_setting "ai_limits" (page Settings > AI Usage).
"""
import logging
import uuid
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, insert, select

from app.extensions import db
from app.models.aiUsage import AiUsage
from app.models.companies import Company
from app.models.issueTracker import AppSetting

log = logging.getLogger(__name__)

IST = timedelta(hours=5, minutes=30)
SETTING = "ai_limits"
OK, FAILED, SAVED = "ok", "failed", "saved"

# name: (default, lowest, highest, group, text on the settings screen)
FIELDS = {
    "monthly_budget": (5000, 0, 10**7, "Limits", "AI budget per month (₹, 0 = no limit)"),
    "warn_percent": (80, 1, 100, "Limits", "Warn when this much of the budget is used (%)"),
    "user_daily_calls": (100, 0, 10**5, "Limits", "GRN: documents a user may read per day (0 = no limit)"),
    "grn_enabled": (1, 0, 1, "Modules", "GRN: read documents, on (1) or off (0)"),
    "sarvam_input": (14, 0, 10**5, "Prices", "Sarvam: ₹ per 1 million input tokens"),
    "sarvam_cached": (0.25, 0, 10**5, "Prices", "Sarvam: ₹ per 1 million cached input tokens"),
    "sarvam_output": (55, 0, 10**5, "Prices", "Sarvam: ₹ per 1 million output tokens"),
    "sarvam_page": (1, 0, 10**4, "Prices", "Sarvam document reader: ₹ per page (photo or scan)"),
    "sarvam_page_advanced": (2.5, 0, 10**4, "Prices", "Sarvam document reader: ₹ per page (read again, more carefully)"),
}

READER, READER_ADVANCED = "sarvam-vision", "sarvam-vision advanced"      # names in ai_usage; billed per page, not by tokens

class AiError(Exception):
    """A problem to show to the user as it is. retry: the same call may work in a minute."""

    def __init__(self, message, code, retry=False):
        super().__init__(message)
        self.code, self.retry = code, retry


# ── settings ─────────────────────────────────────────────────────

def settings(conn=None):
    saved = (conn or db.session).execute(select(AppSetting.value).where(AppSetting.key == SETTING)).scalar()
    saved = saved if isinstance(saved, dict) else {}
    return {name: saved.get(name, f[0]) for name, f in FIELDS.items()}


def save_settings(changes, user_id):
    """Save the sent values; ValueError says what is wrong."""
    if not isinstance(changes, dict) or not changes:
        raise ValueError("Nothing to save")
    values = settings()
    for name, value in changes.items():
        if name not in FIELDS:
            raise ValueError(f"Unknown setting: {name}")
        _, low, high, _, text = FIELDS[name]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
            raise ValueError(f"{text}: please enter a number from {low} to {high}")
        values[name] = value
    row = db.session.get(AppSetting, SETTING) or AppSetting(key=SETTING)
    row.value, row.updated_by = values, user_id
    db.session.add(row)
    db.session.commit()
    return values


def describe_settings():
    values = settings()
    return [{"name": n, "value": values[n], "default": f[0], "min": f[1], "max": f[2], "group": f[3], "label": f[4]} for n, f in FIELDS.items()]


# ── cost ─────────────────────────────────────────────────────────

def cost_inr(model, tokens, limits):
    """None when the number of pages is not known: an unknown cost must not look like a free call."""
    if model in (READER, READER_ADVANCED):
        if "pages" not in tokens:
            return Decimal(0)           # it was never started
        price = limits["sarvam_page_advanced" if model == READER_ADVANCED else "sarvam_page"]
        return None if tokens["pages"] is None else round(Decimal(str(price)) * tokens["pages"], 6)
    total, cached, out = (tokens.get(k, 0) for k in ("input", "cached", "output"))
    rupees = (total - cached) * limits["sarvam_input"] + cached * limits["sarvam_cached"] + out * limits["sarvam_output"]
    return round(Decimal(str(rupees)) / 1_000_000, 6)


def sarvam_tokens(answer):
    usage = answer.usage
    if not usage:
        return {}
    cached = getattr(getattr(usage, "prompt_tokens_details", None), "cached_tokens", 0) or 0
    return {"input": usage.prompt_tokens or 0, "cached": cached, "output": usage.completion_tokens or 0}


# ── recording ────────────────────────────────────────────────────

def _company_id(conn):
    """The ERP belongs to one company; with several in the list the project says more than a guess."""
    ids = conn.execute(select(Company.id).limit(2)).scalars().all()
    return ids[0] if len(ids) == 1 else None


def record(*, feature, module, provider, model, user_id=None, project_code=None, tokens=None, status=OK, error=None, provider_ref=None, duration_ms=None):
    """Write one row, in its own transaction: the caller's work is neither committed nor undone by it.
    The id of the row, or None: a call that was answered must not fail because of its bookkeeping."""
    tokens = tokens or {}
    try:
        with db.engine.begin() as conn:
            cost = Decimal(0) if status == SAVED else cost_inr(model, tokens, settings(conn))
            return conn.execute(insert(AiUsage).values(
                request_id=str(uuid.uuid4()), user_id=user_id, company_id=_company_id(conn), project_code=project_code, module=module,
                feature=feature, provider=provider, model=model, input_tokens=tokens.get("input", 0), cached_tokens=tokens.get("cached", 0),
                output_tokens=tokens.get("output", 0), pages=tokens.get("pages"), cost_inr=cost, status=status, error=str(error)[:300] if error else None,
                provider_ref=provider_ref, duration_ms=duration_ms, created_at=datetime.utcnow(),
            ).returning(AiUsage.id)).scalar()
    except Exception:
        log.exception("AI usage was not recorded: %s %s %s", feature, model, tokens)
        return None


# ── limits ───────────────────────────────────────────────────────

def day_start():
    return (datetime.utcnow() + IST).replace(hour=0, minute=0, second=0, microsecond=0) - IST


def month_start(month=None):
    """The first moment (UTC) of this month in India, or of "2027-01"."""
    local = datetime.strptime(month, "%Y-%m") if month else (datetime.utcnow() + IST).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return local - IST


def spent_this_month():
    return float(db.session.query(func.coalesce(func.sum(AiUsage.cost_inr), 0)).filter(AiUsage.created_at >= month_start()).scalar())


def budget_state(limits=None):
    """{"spent", "budget", "percent", "level"}; level 0 = fine, 1 = warning, 2 = used up."""
    limits = limits or settings()
    spent, budget = spent_this_month(), limits["monthly_budget"]
    percent = round(100 * spent / budget, 1) if budget else 0
    level = 0 if not budget or percent < limits["warn_percent"] else 1 if percent < 100 else 2
    return {"spent": round(spent, 2), "budget": budget, "percent": percent, "level": level}


def check_limits(user_id=None, feature=None):
    """AiError when the month's budget is used up, or the user's calls of the day for this feature."""
    limits = settings()
    if budget_state(limits)["level"] == 2:
        raise AiError("The AI budget of this month is used up. Please ask the admin.", 429)
    most = limits["user_daily_calls"]
    if feature and most:
        used = AiUsage.query.filter(AiUsage.user_id == user_id, AiUsage.feature == feature, AiUsage.status != SAVED,
                                    AiUsage.created_at >= day_start()).count()
        if used >= most:
            raise AiError(f"You have used all {most:g} AI requests for today. Please try again tomorrow.", 429)

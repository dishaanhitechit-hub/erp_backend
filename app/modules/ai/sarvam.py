"""
Sarvam AI (https://docs.sarvam.ai): one call that answers with a JSON object.

Environment: SARVAM_API_KEY (required), SARVAM_MODEL, AI_DAILY_LIMIT_PER_USER,
AI_EXPLAIN=on (the AI may see figures and give a conclusion, see finance_think.py).
"""
import json
import logging
import os
from datetime import datetime, timedelta

import httpx
from sarvamai import SarvamAI
from sarvamai.core.api_error import ApiError

from app.extensions import db
from app.models.aiUsage import AiUsage
from app.utils.resilience import breaker

log = logging.getLogger(__name__)

DEFAULT_MODEL = "deepseekv4.1-flash-1214"
DEFAULT_DAILY_LIMIT = 50
TIMEOUT = 20  # seconds; Gunicorn ends a request after 30
IST = timedelta(hours=5, minutes=30)

_client = None


class AiError(Exception):
    """A problem to show to the user as it is."""

    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


def _get_client():
    global _client
    if _client is None:
        key = os.getenv("SARVAM_API_KEY")
        if not key:
            raise AiError("The AI is not set up yet. Please ask the admin to add the Sarvam key.", 503)
        _client = SarvamAI(api_subscription_key=key, timeout=TIMEOUT)
    return _client


def check_daily_limit(user_id, feature):
    limit = int(os.getenv("AI_DAILY_LIMIT_PER_USER") or DEFAULT_DAILY_LIMIT)
    midnight = (datetime.utcnow() + IST).replace(hour=0, minute=0, second=0, microsecond=0) - IST
    used = AiUsage.query.filter(AiUsage.user_id == user_id, AiUsage.feature == feature,
                                AiUsage.created_at >= midnight).count()
    if used >= limit:
        raise AiError(f"You have used all {limit} AI questions for today. Please try again tomorrow.", 429)


def _check_monthly_budget():
    """The limit for all AI calls together, set on the Financial Advisor page."""
    from app.modules.finance.advisor import insight, settings
    b = insight.budget(settings.load())
    if b["allMonthUsed"] >= b["allMonthLimit"]:
        raise AiError("The AI token budget of this month is used up. Please ask the admin.", 429)


def ask_json(system_prompt, user_message, user_id, feature, max_tokens=600, timeout=TIMEOUT):
    """The model's answer as a dict; None when it is not a JSON object. Records the tokens used."""
    client = _get_client()
    _check_monthly_budget()
    model = os.getenv("SARVAM_MODEL") or DEFAULT_MODEL
    db.session.rollback()  # give the connection back: the call can take seconds
    answer = _call(client, model, system_prompt, user_message, max_tokens, timeout)

    usage = answer.usage
    db.session.add(AiUsage(
        user_id=user_id, feature=feature, model=model,
        input_tokens=(usage.prompt_tokens if usage else 0) or 0,
        output_tokens=(usage.completion_tokens if usage else 0) or 0,
    ))
    db.session.commit()
    return _json_object(answer.choices[0].message.content if answer.choices else None)


def _call(client, model, system_prompt, user_message, max_tokens, timeout):
    refused = None
    with breaker("sarvam").protect():
        try:
            return client.chat.completions_v2(
                model=model,
                messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": user_message}],
                temperature=0,
                reasoning_effort="none",  # thinking is billed as output
                max_tokens=max_tokens,
                response_format={"type": "json_object"},
                request_options={"max_retries": 0, "timeout_in_seconds": timeout},
            )
        except ApiError as exc:
            if exc.status_code is None or exc.status_code == 429 or exc.status_code >= 500:
                log.warning("Sarvam is not answering: HTTP %s", exc.status_code)
                breaker("sarvam").record_failure(f"HTTP {exc.status_code}")
            refused = exc  # otherwise the service is up: wrong key, no credit or a bad request
        except httpx.HTTPError as exc:
            log.warning("Sarvam is not answering: %s", type(exc).__name__)
            breaker("sarvam").record_failure(type(exc).__name__)
            refused = exc
    if isinstance(refused, ApiError) and refused.status_code and refused.status_code < 500 \
            and refused.status_code != 429:
        log.error("Sarvam refused the call: HTTP %s %s", refused.status_code, refused.body)
        raise AiError("The AI service refused the request. Please ask the admin to check the Sarvam key and credit.", 503)
    raise AiError("The AI service is not answering right now. Please try again in a minute.", 503)


def _json_object(text):
    start, end = (text or "").find("{"), (text or "").rfind("}")
    if start < 0 or end < start:
        return None
    try:
        value = json.loads(text[start:end + 1])
    except ValueError:
        return None
    return value if isinstance(value, dict) else None

"""
Sarvam AI (https://docs.sarvam.ai): one call that answers with a JSON object.

Environment: SARVAM_API_KEY (required), SARVAM_MODEL (must be able to see pictures), AI_DAILY_LIMIT_PER_USER,
AI_PROVIDER=off (no AI for documents, photos, reports; Ask AI stays),
AI_EXPLAIN=on (the AI may see figures and give a conclusion, see finance_think.py).
"""
import base64
import json
import logging
import os
import time

import httpx
from sarvamai import SarvamAI
from sarvamai.core.api_error import ApiError

from app.extensions import db
from app.models.aiUsage import AiUsage
from app.modules.ai import usage
from app.modules.ai.usage import IST, AiError  # noqa: F401 (imported from here by the finance modules)
from app.utils.resilience import ServiceUnavailableError, breaker

log = logging.getLogger(__name__)

DEFAULT_MODEL = "deepseekv4.1-flash-1214"
DEFAULT_DAILY_LIMIT = 50
TIMEOUT = 20  # seconds; Gunicorn ends a request after 30

_client = None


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
    used = AiUsage.query.filter(AiUsage.user_id == user_id, AiUsage.feature == feature, AiUsage.status == usage.OK,
                                AiUsage.created_at >= usage.day_start()).count()
    if used >= limit:
        raise AiError(f"You have used all {limit} AI questions for today. Please try again tomorrow.", 429)


def check_monthly_budget():
    """The limits for all AI calls together: in rupees (AI Usage page) and in tokens (Financial Advisor page)."""
    usage.check_limits()
    from app.modules.finance.advisor import insight, settings
    b = insight.budget(settings.load())
    if b["allMonthUsed"] >= b["allMonthLimit"]:
        raise AiError("The AI token budget of this month is used up. Please ask the admin.", 429)


def ask_json(system_prompt, user_message, user_id, feature, max_tokens=600, timeout=TIMEOUT):
    """The model's answer as a dict; None when it is not a JSON object. Records the tokens used."""
    client = _get_client()
    check_monthly_budget()
    model = chat_model()
    db.session.rollback()  # give the connection back: the call can take seconds
    started = time.monotonic()
    about = {"feature": feature, "module": "finance", "provider": "sarvam", "model": model, "user_id": user_id}
    try:
        answer = _call(client, model, system_prompt, user_message, max_tokens, timeout)
    except AiError as exc:
        usage.record(**about, status=usage.FAILED, error=exc.__cause__ or exc, duration_ms=round((time.monotonic() - started) * 1000))
        raise
    usage.record(**about, tokens=usage.sarvam_tokens(answer), provider_ref=getattr(answer, "id", None),
                 duration_ms=round((time.monotonic() - started) * 1000))
    return _json_object(answer.choices[0].message.content if answer.choices else None)


def _call(client, model, system_prompt, user_message, max_tokens, timeout, response_format=None):
    return _guarded("sarvam", lambda: client.chat.completions_v2(
        model=model,
        messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": user_message}],
        temperature=0,
        reasoning_effort="none",  # thinking is billed as output
        max_tokens=max_tokens,
        response_format=response_format or {"type": "json_object"},
        request_options={"max_retries": 0, "timeout_in_seconds": timeout},
    ))


def _guarded(service, call):
    """call() through the circuit breaker of the service. A problem comes as AiError; its __cause__ has the details for the log."""
    refused = None
    with breaker(service).protect():
        try:
            return call()
        except ApiError as exc:
            if exc.status_code is None or exc.status_code == 429 or exc.status_code >= 500:
                log.warning("Sarvam is not answering: HTTP %s", exc.status_code)
                breaker(service).record_failure(f"HTTP {exc.status_code}")
            refused = exc  # otherwise the service is up: wrong key, no credit or a bad request
        except httpx.HTTPError as exc:
            log.warning("Sarvam is not answering: %s", type(exc).__name__)
            breaker(service).record_failure(type(exc).__name__)
            refused = exc
    cause = Exception(f"HTTP {refused.status_code}: {refused.body}" if isinstance(refused, ApiError) else type(refused).__name__)
    if isinstance(refused, ApiError) and refused.status_code and refused.status_code < 500 \
            and refused.status_code != 429:
        log.error("Sarvam refused the call: HTTP %s %s", refused.status_code, refused.body)
        raise AiError("The AI service refused the request. Please ask the admin to check the Sarvam key and credit.", 503) from cause
    raise AiError("The AI service is not answering right now. Please try again in a minute.", 503, retry=True) from cause


# ── for gateway.py ───────────────────────────────────────────────

def available():
    return bool(os.getenv("SARVAM_API_KEY")) and (os.getenv("AI_PROVIDER") or "").strip().lower() != "off"


def chat_model():
    return os.getenv("SARVAM_MODEL") or DEFAULT_MODEL


def chat(system_prompt, text, name, schema, max_tokens, timeout, jpeg=None):
    """The raw answer of the chat model, held to the JSON schema. jpeg: a picture it shall look at."""
    picture = jpeg and {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{base64.standard_b64encode(jpeg).decode()}"}}
    message = [picture, {"type": "text", "text": text}] if picture else text
    return _call(_get_client(), chat_model(), system_prompt, message, max_tokens, timeout,
                 {"type": "json_schema", "json_schema": {"name": name, "strict": True, "schema": schema}})


class ReadingFailed(AiError):
    """pages: what will be billed, None = not known. going_on: the job still runs, so it can be asked for again."""

    def __init__(self, message, code, pages=None, going_on=False):
        super().__init__(message, code, retry=going_on)
        self.pages, self.going_on = pages, going_on


DOCUMENTS = "sarvam_documents"      # a breaker of its own: trouble with documents must not stop the question box
POLL_SECONDS = 1.5
_ENDED = ("completed", "partially_completed", "failed", "rejected")


def start_reading(file, schema, instructions, advanced, seconds):
    """Hand a PDF or photo to Sarvam's document reader (billed per page). file: (name, bytes, type). The id of the job."""
    return _guarded(DOCUMENTS, lambda: _get_client().doc_ai.extract(
        file=[file], schema=json.dumps(schema), instructions=instructions, language="en-IN", output_format="json",
        mode="advanced" if advanced else "basic", auto_orient=True, request_options={"max_retries": 0, "timeout_in_seconds": seconds},
    )).job_id


def finish_reading(job_id, seconds):
    """(fields, annotations, pages) when the job is done; ReadingFailed otherwise."""
    docs, end, missed = _get_client().doc_ai, time.monotonic() + seconds, 0
    options = {"max_retries": 0, "timeout_in_seconds": max(3, min(TIMEOUT, round(seconds)))}
    while True:
        try:
            job = _guarded(DOCUMENTS, lambda: docs.get_status(job_id, request_options=options))
            missed = 0
            if job.status in _ENDED:
                break
        except (AiError, ServiceUnavailableError):
            missed += 1             # the job goes on without us: one lost answer is no reason to pay for a new one
            if missed == 3:
                raise ReadingFailed("The AI service is not answering right now. Please try again in a minute.", 503, going_on=True) from None
        if time.monotonic() > end:
            raise ReadingFailed("Reading takes longer than usual. Please try again in a minute; it is not paid twice.", 504, going_on=True)
        time.sleep(POLL_SECONDS)
    pages = job.usage.pages_total or job.usage.pages_processed
    if job.status != "completed":
        log.warning("Sarvam document job %s: %s %s", job_id, job.status, getattr(job.error, "code", None))
        raise ReadingFailed("Some pages could not be read. Please upload a clearer scan or photo." if job.status == "partially_completed"
                            else "The document could not be read. Please upload a clearer scan or photo, or fill the form by hand.", 422, pages)
    try:
        out = _guarded(DOCUMENTS, lambda: docs.get_results(job_id, format="json", request_options=options))
    except (AiError, ServiceUnavailableError) as exc:
        raise ReadingFailed("The AI service is not answering right now. Please try again in a minute; it is not paid twice.", 503, pages, going_on=True) from exc
    return out.result, out.annotations, pages


def _json_object(text):
    start, end = (text or "").find("{"), (text or "").rfind("}")
    if start < 0 or end < start:
        return None
    try:
        value = json.loads(text[start:end + 1])
    except ValueError:
        return None
    return value if isinstance(value, dict) else None

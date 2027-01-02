"""
The one way for a module to have something read by the AI and get checked, structured data back. Provider: Sarvam.

    answer = ask(TASK, text="…", user_id=…, module="grn", project_code=…, cache_key=sha256)
    answer = ask(TASK, text="…", jpeg=data, …)
    answer = ask(TASK, file=("bill.jpg", data, "image/jpeg"), …)
    answer.data        a dict that has the shape of TASK.schema
    answer.confidence  {"invoice_no": 0.98, "lines.1.qty": 0.7}: how sure the document reader is; empty for text
    AiError            everything else; its message is written for the user

text and jpeg go to the chat model (billed by tokens): for text, for what a site photo shows, and for a photo of a paper when
somebody waits in front of the screen. file goes to the document reader (billed per page): slower, made for bills and scans.
In this order: a saved answer (free) -> limits -> one call, never repeated by itself -> validation -> ai_usage.
The caller's database session is rolled back before the call (it can take a minute): load what you need afterwards.
Gunicorn ends a web request after 30 seconds: inside one, a call gets WEB_SECONDS. Longer work goes through jobs.py.
"""
import hashlib
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from flask import has_request_context
from flask_jwt_extended import get_jwt_identity, verify_jwt_in_request
from sqlalchemy import delete

from app.extensions import db
from app.models.aiUsage import AiAnswer
from app.modules.ai import sarvam, usage
from app.modules.ai.usage import AiError
from app.utils import runtime_store
from app.utils.resilience import ServiceUnavailableError

log = logging.getLogger(__name__)

WEB_SECONDS, BACKGROUND_SECONDS = 22, 90
JOB_KEPT = 30 * 60      # seconds: how long a slow reading can still be fetched instead of being paid again
NOT_SET_UP = "The AI is not set up on the server. Please fill the form by hand."
TOO_BUSY = "The AI service is not answering right now. Please try again in a minute, or fill the form by hand."
UNUSABLE = "The AI gave no usable answer. Please try again, or fill the form by hand."


@dataclass(frozen=True)
class Task:
    feature: str            # name in ai_usage
    system: str             # the instructions, at most 8000 characters
    schema: dict            # JSON schema of the answer; every field required
    text_only: tuple = ()   # fields the document reader is not asked for (it gives a confidence for every field instead)
    max_tokens: int = 8000
    keep_days: int = 90     # how long an answer is used again; short when it holds personal data
    user_limit: bool = False    # counts for "documents a user may read per day"


@dataclass(frozen=True)
class Answer:
    data: dict
    confidence: dict
    usage_id: int
    model: str
    saved: bool             # answered without a call


def ask(task, *, text=None, jpeg=None, file=None, careful=False, user_id, module, project_code=None, cache_key=None):
    """Either text (with a picture, if you like) or file. careful: the document reader reads twice and compares (costs more per page).
    cache_key: a hash of the content, when the same content may come again (an uploaded file)."""
    model = sarvam.chat_model() if file is None else usage.READER_ADVANCED if careful else usage.READER
    about = {"feature": task.feature, "module": module, "provider": "sarvam", "model": model, "user_id": user_id, "project_code": project_code}
    if not cache_key:
        return _call(task, text, jpeg, file, careful, about, None)
    prompt = json.dumps([task.feature, task.system, task.schema], sort_keys=True)
    key = hashlib.sha256(f"{cache_key}|{model}|{prompt}".encode()).hexdigest()
    found = _saved(key, about)
    if found:
        return found
    claim = f"ai:{key}"
    if not runtime_store.claim(claim, BACKGROUND_SECONDS * 2, owner=user_id):
        return _wait(key, about)
    try:
        return _saved(key, about) or _call(task, text, jpeg, file, careful, about, key)
    finally:
        runtime_store.release(claim)


def seconds_allowed():
    return WEB_SECONDS if has_request_context() else BACKGROUND_SECONDS


def current_user_id():
    """Who is logged in; None in the background and for the website's visitors."""
    if not has_request_context():
        return None
    try:
        verify_jwt_in_request(optional=True)
        return int(get_jwt_identity())
    except Exception:
        return None


def _saved(key, about):
    db.session.rollback()       # a fresh look: another request may just have saved it
    row = AiAnswer.query.filter(AiAnswer.key == key, AiAnswer.expires_at > datetime.utcnow()).first()
    return Answer(row.payload["data"], row.payload["confidence"], usage.record(**about, status=usage.SAVED), row.model, True) if row else None


def _wait(key, about):
    """Somebody is asking exactly this at the moment: take that answer instead of paying for a second one."""
    end = time.monotonic() + seconds_allowed()
    while time.monotonic() < end:
        time.sleep(0.5)
        found = _saved(key, about)
        if found:
            return found
        if runtime_store.get(f"ai:{key}") is None:
            break               # it ended without an answer
    raise AiError("This document is being read at the moment. Please try again in a few seconds.", 409, retry=True)


def _call(task, text, jpeg, file, careful, about, key):
    if not sarvam.available():
        raise AiError(NOT_SET_UP, 503)
    usage.check_limits(about["user_id"], task.feature if task.user_limit else None)
    db.session.rollback()
    started, paid = time.monotonic(), {}    # paid: tokens or pages, as far as they are known

    def done(status, error=None):
        return usage.record(**about, tokens=paid, status=status, error=error, provider_ref=paid.get("ref"),
                            duration_ms=round((time.monotonic() - started) * 1000))

    try:
        data, confidence = _read_text(task, text, jpeg, paid) if file is None else _read_file(task, file, careful, key, paid)
    except AiError as exc:
        done(usage.FAILED, exc.__cause__ or exc)
        raise
    except ServiceUnavailableError as exc:
        if paid:
            done(usage.FAILED, exc)
        raise AiError(TOO_BUSY, 503, retry=True) from exc   # the breaker is open: nothing was sent
    usage_id = done(usage.OK)
    if key:
        _save(key, task, about["model"], {"data": data, "confidence": confidence})
    return Answer(data, confidence, usage_id, about["model"], False)


def _read_text(task, text, jpeg, paid):
    answer = sarvam.chat(task.system, text, task.feature, task.schema, task.max_tokens, seconds_allowed(), jpeg)
    paid.update(usage.sarvam_tokens(answer), ref=getattr(answer, "id", None))
    choice = answer.choices[0] if answer.choices else None
    if choice is not None and choice.finish_reason == "length":
        raise AiError("The document is too long to be read in one go. Please upload fewer pages.", 422)
    try:
        return validate_ai_response(json.loads(choice.message.content if choice else ""), task.schema), {}
    except (TypeError, ValueError) as exc:
        raise AiError(UNUSABLE, 502) from exc


def _read_file(task, file, careful, key, paid):
    """A job that took too long is fetched by the next try, not started (and paid) again."""
    slow, end = f"ai_doc:{key}", time.monotonic() + seconds_allowed()
    job_id = runtime_store.get(slow) if key else None
    if not job_id:
        wanted = {name: part for name, part in task.schema["properties"].items() if name not in task.text_only}
        job_id = sarvam.start_reading(file, _plain_schema({**task.schema, "properties": wanted}), task.system, careful, seconds_allowed())
    paid.update(pages=None, ref=job_id)
    try:
        fields, annotations, paid["pages"] = sarvam.finish_reading(job_id, end - time.monotonic())
    except sarvam.ReadingFailed as exc:
        paid["pages"] = exc.pages
        if key and exc.going_on:
            runtime_store.put(slow, job_id, JOB_KEPT)
        elif key:
            runtime_store.release(slow)
        raise
    if key:
        runtime_store.release(slow)
    try:
        return validate_ai_response(_fit(fields, task.schema), task.schema), _confidence(annotations)
    except ValueError as exc:
        raise AiError(UNUSABLE, 502) from exc


def _plain_schema(schema):
    """Only the words of JSON schema that the document reader knows."""
    out = {k: v for k, v in schema.items() if k in ("type", "enum", "description")}
    if "properties" in schema:
        out["properties"] = {name: _plain_schema(part) for name, part in schema["properties"].items()}
    if "items" in schema:
        out["items"] = _plain_schema(schema["items"])
    return out


def _fit(data, schema):
    """The document reader answers null for what it did not find, and a number where a text was asked for."""
    kind = schema["type"]
    if kind == "object":
        data = data if isinstance(data, dict) else {}
        return {name: _fit(data.get(name), part) for name, part in schema["properties"].items()}
    if kind == "array":
        return [_fit(item, schema["items"]) for item in data] if isinstance(data, list) else []
    if kind == "string":
        if "enum" in schema:
            return data if data in schema["enum"] else schema["enum"][-1]
        return "" if data is None else str(data)
    if kind == "boolean":
        return data is not False
    return data if data is not None else 0


def _confidence(notes, path=""):
    """{"qty": {"confidence": 0.9, "sources": …}} -> {"qty": 0.9}; list items are counted from 1."""
    out = {}
    if isinstance(notes, dict) and isinstance(notes.get("confidence"), (int, float)):
        out[path] = notes["confidence"]
    elif isinstance(notes, (dict, list)):
        for name, part in notes.items() if isinstance(notes, dict) else enumerate(notes, 1):
            out.update(_confidence(part, f"{path}.{name}" if path else str(name)))
    return out


def _save(key, task, model, payload):
    now = datetime.utcnow()
    try:
        db.session.execute(delete(AiAnswer).where(AiAnswer.expires_at <= now))
        db.session.merge(AiAnswer(key=key, feature=task.feature, model=model, payload=payload, created_at=now, expires_at=now + timedelta(days=task.keep_days)))
        db.session.commit()
    except Exception:           # the answer is there; only the saving failed
        db.session.rollback()
        log.exception("AI answer was not saved")


# ── validation ───────────────────────────────────────────────────

_TYPES = {"object": dict, "array": list, "string": str, "boolean": bool, "integer": int, "number": (int, float)}


def validate_ai_response(data, schema, path="answer"):
    """The data again when it has the shape of the schema, else ValueError. Fields that were not asked for are refused."""
    kind = schema["type"]
    if not isinstance(data, _TYPES[kind]) or (kind in ("integer", "number") and isinstance(data, bool)):
        raise ValueError(f"{path} is not of type {kind}")
    if "enum" in schema and data not in schema["enum"]:
        raise ValueError(f"{path} has a value that is not allowed")
    if kind == "object":
        if set(data) != set(schema["properties"]):
            raise ValueError(f"{path} has missing or extra fields: {sorted(set(data) ^ set(schema['properties']))}")
        for name, part in schema["properties"].items():
            validate_ai_response(data[name], part, f"{path}.{name}")
    elif kind == "array":
        for n, item in enumerate(data):
            validate_ai_response(item, schema["items"], f"{path}[{n}]")
    return data

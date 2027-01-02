"""
AI work that may take longer than a web request (Gunicorn ends those after 30 seconds).

    job_id = start(fn, user_id, *args)     runs fn(*args) in the background; fn returns something JSON can hold
    state(job_id, user_id)                 {"status": "running" | "done" | "failed", "result", "error", "code"}

Only the user who started a job can see it. A job is forgotten after KEEP seconds.
"""
import logging
import uuid

from app.modules.ai.usage import AiError
from app.utils import runtime_store
from app.utils.background import run_in_background

log = logging.getLogger(__name__)

KEEP = 15 * 60


def start(fn, user_id, *args):
    job_id = str(uuid.uuid4())
    runtime_store.put(_key(job_id), {"user": user_id, "status": "running"}, KEEP)
    run_in_background(_run, job_id, user_id, fn, args)
    return job_id


def _key(job_id):
    return f"ai_job:{job_id}"


def _run(job_id, user_id, fn, args):
    try:
        out = {"status": "done", "result": fn(*args)}
    except AiError as exc:
        out = {"status": "failed", "error": str(exc), "code": exc.code}
    except Exception:
        log.exception("AI job %s failed", getattr(fn, "__qualname__", fn))
        out = {"status": "failed", "error": "The document could not be read. Please fill the form by hand.", "code": 500}
    runtime_store.put(_key(job_id), {"user": user_id, **out}, KEEP)


def state(job_id, user_id):
    job = runtime_store.get(_key(job_id))
    if not job or job.pop("user") != user_id:
        raise AiError("This request is not known any more. Please upload the document again.", 404)
    return job

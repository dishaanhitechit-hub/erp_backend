"""Shared bits for Planning: errors, parsing, numbering and the approval flow
used by both L1 Schedule and Monthly Plan (same steps as Budget)."""
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from functools import wraps

from sqlalchemy.exc import SQLAlchemyError

from app.extensions import db
from app.models.user import User
from app.response import res
from app.utils.batch_reads import read_ahead
from app.modules.work_flow import (
    get_first_approver, get_next_approver, get_gap_level, is_current_approver,
    create_history, get_history, get_approval_steps, get_my_approval_status,
)

L1_MODULE = "l1_schedule"
MONTHLY_MODULE = "monthly_planning"


class PlanError(Exception):
    def __init__(self, msg, code=400):
        super().__init__(msg)
        self.msg, self.code = msg, code


def wrap(fn):
    """PlanError → JSON; anything unexpected → rollback + 500."""
    @wraps(fn)
    def inner(*a, **kw):
        try:
            return fn(*a, **kw)
        except PlanError as e:
            db.session.rollback()
            return res(e.msg, [], e.code)
        except SQLAlchemyError as e:
            db.session.rollback()
            return res(str(e.__class__.__name__) + ": database error", [], 500)
        except Exception as e:  # noqa: BLE001
            db.session.rollback()
            return res(str(e), [], 500)
    return inner


def uid(user_id):
    try:
        return int(user_id)
    except (TypeError, ValueError):
        raise PlanError("Invalid user", 401)


def need_project(code):
    code = (code or "").strip()
    if not code:
        raise PlanError("projectCode required")
    return code


def parse_date(val, field, required=False):
    if val in (None, ""):
        if required:
            raise PlanError(f"{field} is required")
        return None
    try:
        return datetime.strptime(str(val).strip()[:10], "%Y-%m-%d").date()
    except ValueError:
        raise PlanError(f"{field} must be YYYY-MM-DD")


def parse_month(val):
    """'2026-12' or '2026-12-01' → date(2026, 12, 1)."""
    s = str(val or "").strip()
    try:
        return datetime.strptime(s[:7], "%Y-%m").date().replace(day=1)
    except ValueError:
        raise PlanError("month must be YYYY-MM")


def month_end(d):
    nxt = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
    return nxt - timedelta(days=1)


def parse_qty(val, field, allow_zero=True):
    if val in (None, ""):
        val = 0
    try:
        q = Decimal(str(val).strip())
    except (InvalidOperation, ValueError):
        raise PlanError(f"{field} must be a number")
    if q < 0 or (q == 0 and not allow_zero):
        raise PlanError(f"{field} must be more than 0" if not allow_zero else f"{field} cannot be negative")
    return q


def f(v):
    return float(v) if v is not None else None


def d(v):
    return v.isoformat() if v else None


def ts(v):
    return v.strftime("%Y-%m-%d %H:%M") if v else None


def read_usernames(docs):
    """Before a list calls username() for each row: read its creators once."""
    read_ahead(User, [d.created_by for d in docs])


def username(user_id):
    if not user_id:
        return None
    u = User.query.get(user_id)
    return u.username if u else None


def next_no(model, col, prefix, lock_key):
    """PREFIX0001 style number, serialised with an advisory lock."""
    db.session.execute(db.text(f"SELECT pg_advisory_xact_lock({lock_key})"))
    last = db.session.query(getattr(model, col)).filter(getattr(model, col).like(f"{prefix}%")) \
        .order_by(model.id.desc()).first()
    num = 0
    if last:
        try:
            num = int(last[0][len(prefix):])
        except ValueError:
            num = 0
    return f"{prefix}{num + 1:04d}"


# ── approval flow (L1 + Monthly) ─────────────────────────────────────────────

def workflow_fields(doc):
    return {
        "workflowStatus": doc.workflow_status,
        "currentLevel": doc.current_level,
        "locked": bool(doc.locked),
        "revisionNo": doc.revision_no or 0,
        "isCurrent": bool(doc.is_current),
        "parentId": doc.parent_id,
        "status": doc.status,
        "remarks": doc.remarks,
        "createdBy": username(doc.created_by),
        "createdAt": ts(doc.created_at),
        "submittedBy": username(doc.submitted_by),
        "submittedAt": ts(doc.submitted_at),
        "approvedBy": username(doc.approved_by),
        "finalApprovedAt": ts(doc.final_approved_at),
        "rejectedBy": username(doc.rejected_by),
        "rejectedAt": ts(doc.rejected_at),
    }


def require_editable(doc):
    if doc.workflow_status not in ("Draft", "Reback"):
        raise PlanError(f"Only a Draft or sent-back plan can be changed (this one is {doc.workflow_status})")


def _make_current(doc):
    """Final approval: this revision becomes the live one, the older one is history."""
    model = type(doc)
    if doc.parent_id:
        old = model.query.get(doc.parent_id)
        if old:
            old.is_current = False
            old.status = "Superseded"
    doc.is_current = True


def submit(doc, module, user_id, check=None):
    if doc.workflow_status not in ("Draft", "Reback"):
        raise PlanError("Already submitted")
    if check:
        check(doc)
    if doc.workflow_status == "Reback":
        doc.current_level = 0
    first = get_first_approver(doc.project_code, module)
    now = datetime.utcnow()
    doc.submitted_at, doc.submitted_by, doc.updated_by, doc.locked = now, user_id, user_id, True
    if not first:
        doc.workflow_status, doc.approved_by, doc.final_approved_at = "Approved", user_id, now
        _make_current(doc)
    else:
        doc.workflow_status, doc.current_level = f"Pending_L{first.level_no}", first.level_no
    create_history(project_code=doc.project_code, module_code=module, record_id=doc.id,
                   level_no=doc.current_level, action="SUBMIT", action_by=user_id)
    db.session.commit()
    return res("Submitted" if first else "Approved (no approver set for this project)",
               {"id": doc.id, "workflowStatus": doc.workflow_status}, 200)


def _pending_approver(doc, module, user_id):
    if not (doc.workflow_status or "").startswith("Pending"):
        raise PlanError("Not pending approval")
    if not is_current_approver(doc.project_code, module, doc.current_level, user_id):
        raise PlanError("You are not the current approver", 403)


def approve(doc, module, user_id, comments=None):
    _pending_approver(doc, module, user_id)
    gap = get_gap_level(doc.project_code, module, doc.current_level)
    if gap:
        raise PlanError(f"L{gap} is not assigned. Please assign before approving.")
    nxt = get_next_approver(doc.project_code, module, doc.current_level)
    create_history(project_code=doc.project_code, module_code=module, record_id=doc.id,
                   level_no=doc.current_level, action="APPROVE" if nxt else "FINAL_APPROVE",
                   action_by=user_id, comments=comments)
    if nxt:
        doc.current_level, doc.workflow_status = nxt.level_no, f"Pending_L{nxt.level_no}"
    else:
        doc.workflow_status, doc.locked = "Approved", True
        doc.approved_by, doc.final_approved_at = user_id, datetime.utcnow()
        _make_current(doc)
    doc.updated_by = user_id
    db.session.commit()
    return res("Approved", {"id": doc.id, "workflowStatus": doc.workflow_status,
                            "currentLevel": doc.current_level}, 200)


def reback(doc, module, user_id, comments=None):
    _pending_approver(doc, module, user_id)
    if not comments:
        raise PlanError("Comments required to send back")
    doc.workflow_status, doc.locked = "Reback", False
    doc.correction_sent_at, doc.updated_by = datetime.utcnow(), user_id
    create_history(project_code=doc.project_code, module_code=module, record_id=doc.id,
                   level_no=doc.current_level, action="REBACK", action_by=user_id, comments=comments)
    db.session.commit()
    return res("Sent back for correction", {"id": doc.id, "workflowStatus": doc.workflow_status}, 200)


def reject(doc, module, user_id, comments=None):
    _pending_approver(doc, module, user_id)
    if not comments:
        raise PlanError("Comments required to reject")
    doc.workflow_status, doc.locked, doc.status = "Rejected", True, "Inactive"
    doc.rejected_at, doc.rejected_by, doc.updated_by = datetime.utcnow(), user_id, user_id
    create_history(project_code=doc.project_code, module_code=module, record_id=doc.id,
                   level_no=doc.current_level, action="REJECT", action_by=user_id, comments=comments)
    db.session.commit()
    return res("Rejected", {"id": doc.id, "workflowStatus": doc.workflow_status}, 200)


def history(doc, module):
    rows = get_history(module, doc.id)
    return res("History fetched", {
        "workflowStatus": doc.workflow_status,
        "currentLevel": doc.current_level,
        "approvalSteps": get_approval_steps(doc.project_code, module, doc, rows),
        "history": [{
            "id": r.id, "action": r.action, "level": r.level_no, "comments": r.comments,
            "actionBy": r.user.username if r.user else None,
            "createdAt": r.created_at.strftime("%Y-%m-%d %H:%M:%S") if r.created_at else None,
        } for r in rows],
    }, 200)


def my_status(doc, module, user_id):
    return res("Approval status", get_my_approval_status(doc.project_code, module, doc, user_id), 200)


def today():
    return date.today()

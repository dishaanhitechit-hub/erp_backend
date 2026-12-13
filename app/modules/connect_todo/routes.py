# app/modules/connect_todo/routes.py
"""
Connect To-Do — /connect-todo   (every logged-in user, own items only)

  GET    /items?status=open|done|all     list (open: soonest first; done/all: latest first)
  GET    /users                          ERP people for the "Linked person" pick
  POST   /items                          { contactName, contactPhone?, description? (purpose), linkedUserId? | linkedName?, remindAt }
  PUT    /items/<id>                     same fields (only while OPEN)
  POST   /items/<id>/status              { status: DONE|CANCELLED|OPEN, updateNote?, nextAt? }
                                         DONE + nextAt → a new OPEN item for the same person
  DELETE /items/<id>

remindAt / nextAt: ISO-8601 with an offset or "Z" (the browser sends toISOString()).
A naive value is read as UTC. Answers carry UTC ISO strings ending in "Z".
Changing remindAt resets the two "reminder sent" marks so the new time is reminded.
"""

from datetime import datetime, timezone

from flask import Blueprint, request, g

from app.extensions import db
from app.middleware.auth_middleware import login_required
from app.models.connectTodo import ConnectTodo
from app.models.user import User
from app.response import res
from app.utils.date_utils import created_ts_db

connect_todo_bp = Blueprint("connect_todo", __name__)

STATUSES = ("OPEN", "DONE", "CANCELLED")
MAX_TEXT = 5000


def _uid():
    return g.current_user.get("id")


def _parse_dt(value):
    """ISO string → naive UTC datetime, or None."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.replace(second=0, microsecond=0)


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def _user_names(rows):
    ids = {t.linked_user_id for t in rows if t and t.linked_user_id}
    if not ids:
        return {}
    return {u.id: u.username for u in User.query.filter(User.id.in_(ids)).all()}


def to_dict(t, names=None):
    names = names if names is not None else _user_names([t])
    return {
        "id": t.id,
        "contactName": t.contact_name,
        "contactPhone": t.contact_phone,
        "description": t.description,
        "linkedUserId": t.linked_user_id,
        "linkedName": t.linked_name,
        "linkedUserName": names.get(t.linked_user_id) or t.linked_name,  # what the list shows
        "remindAt": _iso(t.remind_at),
        "status": t.status,
        "updateNote": t.update_note,
        "doneAt": _iso(t.done_at),
        "parentId": t.parent_id,
        "remindedBefore": t.reminded_before_at is not None,
        "remindedOnTime": t.reminded_on_time_at is not None,
        "createdTs": created_ts_db(t.created_at),
    }


def _own(item_id):
    t = ConnectTodo.query.filter_by(id=item_id, user_id=_uid(), is_deleted=False).first()
    return t


def _fields(body, partial=False):
    """Validated column values from the request body, or (None, error)."""
    out = {}
    if not partial or "contactName" in body:
        name = (body.get("contactName") or "").strip()
        if not name:
            return None, "Enter whom to connect"
        out["contact_name"] = name[:150]
    if "contactPhone" in body:
        phone = (body.get("contactPhone") or "").strip()
        out["contact_phone"] = phone[:20] or None
    if "description" in body:
        desc = (body.get("description") or "").strip()
        out["description"] = desc[:MAX_TEXT] or None
    if "linkedUserId" in body or "linkedName" in body:
        lid = body.get("linkedUserId")
        out["linked_name"] = None
        if lid in (None, "", 0):
            out["linked_user_id"] = None
            out["linked_name"] = (body.get("linkedName") or "").strip()[:150] or None
        else:
            try:
                lid = int(lid)
            except (TypeError, ValueError):
                return None, "Unknown linked person"
            if not User.query.get(lid):
                return None, "Unknown linked person"
            out["linked_user_id"] = lid
    if not partial or "remindAt" in body:
        when = _parse_dt(body.get("remindAt"))
        if not when:
            return None, "Enter a valid date and time"
        out["remind_at"] = when
    return out, None


@connect_todo_bp.route("/items", methods=["GET"])
@login_required
def list_items():
    status = (request.args.get("status") or "open").lower()
    q = ConnectTodo.query.filter_by(user_id=_uid(), is_deleted=False)
    if status == "open":
        q = q.filter(ConnectTodo.status == "OPEN").order_by(ConnectTodo.remind_at.asc())
    elif status == "done":
        q = q.filter(ConnectTodo.status != "OPEN").order_by(ConnectTodo.remind_at.desc())
    else:
        q = q.order_by(ConnectTodo.remind_at.desc())
    rows = q.limit(1000).all()
    names = _user_names(rows)
    return res("OK", {"items": [to_dict(t, names) for t in rows]})


@connect_todo_bp.route("/users", methods=["GET"])
@login_required
def list_users():
    rows = User.query.filter(User.is_active.isnot(False)).order_by(User.username.asc()).all()
    return res("OK", {"users": [{"id": u.id, "name": u.username, "empCode": u.emp_code} for u in rows]})


@connect_todo_bp.route("/items", methods=["POST"])
@login_required
def create_item():
    vals, err = _fields(request.get_json(silent=True) or {})
    if err:
        return res(err, None, 400)
    t = ConnectTodo(user_id=_uid(), status="OPEN", **vals)
    db.session.add(t)
    db.session.commit()
    return res("Added", to_dict(t), 201)


@connect_todo_bp.route("/items/<int:item_id>", methods=["PUT"])
@login_required
def update_item(item_id):
    t = _own(item_id)
    if not t:
        return res("Not found", None, 404)
    if t.status != "OPEN":
        return res("Only open items can be edited — reopen it first", None, 400)
    vals, err = _fields(request.get_json(silent=True) or {}, partial=True)
    if err:
        return res(err, None, 400)
    if "remind_at" in vals and vals["remind_at"] != t.remind_at:
        t.reminded_before_at = None
        t.reminded_on_time_at = None
    for k, v in vals.items():
        setattr(t, k, v)
    t.updated_at = datetime.utcnow()
    db.session.commit()
    return res("Saved", to_dict(t))


@connect_todo_bp.route("/items/<int:item_id>/status", methods=["POST"])
@login_required
def set_status(item_id):
    t = _own(item_id)
    if not t:
        return res("Not found", None, 404)
    body = request.get_json(silent=True) or {}
    status = (body.get("status") or "").upper()
    if status not in STATUSES:
        return res("Unknown status", None, 400)

    next_at = None
    if status == "DONE" and body.get("nextAt"):
        next_at = _parse_dt(body.get("nextAt"))
        if not next_at:
            return res("Enter a valid next connect date and time", None, 400)

    now = datetime.utcnow()
    if "updateNote" in body:
        t.update_note = (body.get("updateNote") or "").strip()[:MAX_TEXT] or None
    t.status = status
    t.done_at = now if status != "OPEN" else None
    t.updated_at = now

    nxt = None
    if next_at:
        nxt = ConnectTodo(
            user_id=t.user_id, contact_name=t.contact_name, contact_phone=t.contact_phone,
            description=t.description, linked_user_id=t.linked_user_id, linked_name=t.linked_name,
            remind_at=next_at, status="OPEN", parent_id=t.id,
        )
        db.session.add(nxt)
    db.session.commit()
    return res("Updated", {"item": to_dict(t), "next": to_dict(nxt) if nxt else None})


@connect_todo_bp.route("/items/<int:item_id>", methods=["DELETE"])
@login_required
def delete_item(item_id):
    t = _own(item_id)
    if not t:
        return res("Not found", None, 404)
    t.is_deleted = True
    t.updated_at = datetime.utcnow()
    db.session.commit()
    return res("Deleted", None)

# app/modules/connect_todo/reminder.py
"""
Connect To-Do reminders — run every minute by the scheduler (app/scheduler.py).

For every OPEN item:
  * "before"  — once, when remind_at is 5 minutes away or less (and still ahead);
  * "on time" — once, when remind_at has come (up to GRACE minutes late, so a
                server that was down does not flood people with old reminders).

Each send is claimed with one UPDATE … WHERE reminded_x IS NULL, so it goes out
only once even if two processes run the job. Sends the in-app notice and a
WhatsApp template message to the owner's WhatsApp number (wp_mobile, else mobile) — the creator only, never the linked person.

WhatsApp template: CONNECT_TODO_WA_TEMPLATE (default the approved
"erp_ping_alert": sender_name, ping_type, details, erp_link).
Set CONNECT_TODO_WHATSAPP=false to send only the in-app notice.
"""
import logging
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import update

from app.extensions import db
from app.models.connectTodo import ConnectTodo
from app.models.user import User

log = logging.getLogger(__name__)

BEFORE_MIN = 5
GRACE_MIN = 30
PAGE_PATH = "/task-management/connect-todo"


def _tz():
    return ZoneInfo(os.getenv("MAIL_TIMEZONE") or "Asia/Kolkata")


def _local_text(dt_utc):
    return dt_utc.replace(tzinfo=timezone.utc).astimezone(_tz()).strftime("%d-%m-%Y %I:%M %p")


def _claim(item_id, column):
    """Set the 'sent' mark if not yet set. True when this call set it."""
    col = getattr(ConnectTodo, column)
    r = db.session.execute(
        update(ConnectTodo)
        .where(ConnectTodo.id == item_id, col.is_(None), ConnectTodo.status == "OPEN")
        .values({column: datetime.utcnow()})
    )
    db.session.commit()
    return r.rowcount == 1


def _send(t, kind):
    who = t.contact_name + (f" ({t.contact_phone})" if t.contact_phone else "")
    when = _local_text(t.remind_at)
    title = f"Connect in {BEFORE_MIN} min: {t.contact_name}" if kind == "before" else f"Time to connect: {t.contact_name}"
    about = (t.description or "").strip()
    linked_user = User.query.get(t.linked_user_id) if t.linked_user_id else None
    linked = linked_user.username if linked_user else t.linked_name
    body = f"{who} at {when}" + (f" — {about[:200]}" if about else "") + (f" (linked: {linked})" if linked else "")

    try:
        from app.modules.communication.chatting.notification_service import push_notification
        push_notification(t.user_id, "connect_todo_reminder", title, body,
                          {"id": t.id, "link": f"{PAGE_PATH}?item={t.id}"})
    except Exception:
        db.session.rollback()
        log.warning("connect-todo in-app reminder failed for %s", t.id, exc_info=True)

    if (os.getenv("CONNECT_TODO_WHATSAPP") or "true").lower() in ("0", "false", "no"):
        return
    try:
        from app.modules.communication.whatsapp_service import send_template
        u = User.query.get(t.user_id)
        phone = u and (u.wp_mobile or u.mobile)
        if not phone:
            return
        base = (os.getenv("FRONTEND_BASE_URL") or "").rstrip("/")
        send_template(
            phone=phone,
            template_name=os.getenv("CONNECT_TODO_WA_TEMPLATE", "erp_ping_alert"),
            body_params={
                "sender_name": "ERP Reminder",
                "ping_type": f"Connect in {BEFORE_MIN} min" if kind == "before" else "Connect now",
                "details": body.replace("\n", " ")[:900],
                "erp_link": f"{base}{PAGE_PATH}" if base else PAGE_PATH,
            },
            module_code="connect_todo",
            record_id=t.id,
            event=f"REMIND_{kind.upper()}",
        )
    except Exception:
        log.warning("connect-todo WhatsApp reminder failed for %s", t.id, exc_info=True)


def send_due_reminders(now=None):
    """One pass. Returns (before_sent, on_time_sent)."""
    now = (now or datetime.utcnow()).replace(microsecond=0)
    base = ConnectTodo.query.filter(ConnectTodo.status == "OPEN", ConnectTodo.is_deleted.is_(False))

    before = base.filter(
        ConnectTodo.reminded_before_at.is_(None),
        ConnectTodo.remind_at > now,
        ConnectTodo.remind_at <= now + timedelta(minutes=BEFORE_MIN),
    ).all()
    on_time = base.filter(
        ConnectTodo.reminded_on_time_at.is_(None),
        ConnectTodo.remind_at <= now,
        ConnectTodo.remind_at > now - timedelta(minutes=GRACE_MIN),
    ).all()

    n_before = n_on = 0
    for t in before:
        if _claim(t.id, "reminded_before_at"):
            _send(t, "before")
            n_before += 1
    for t in on_time:
        if _claim(t.id, "reminded_on_time_at"):
            _send(t, "on_time")
            n_on += 1
    return n_before, n_on

# app/models/connectTodo.py
"""
Connect To-Do — a small personal list for every user: whom to connect, about
what, and when. Each row belongs to its owner only.

Reminders (app/modules/connect_todo/reminder.py, scheduler job every minute):
  * WhatsApp + in-app notice 5 minutes before remind_at  → reminded_before_at
  * WhatsApp + in-app notice at remind_at                 → reminded_on_time_at
Each is sent once (the column is set in the same UPDATE that claims it).

Closing an item as DONE with a "next connect" time creates a new OPEN item for
the same person (parent_id points back), so the chain of talks stays visible.
All datetimes are naive UTC. Reminders go to the creator (user_id) only;
the linked person (ERP user linked_user_id, or a typed linked_name) is only shown.
"""

from app.extensions import db


class ConnectTodo(db.Model):
    __tablename__ = "connect_todo"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)

    contact_name = db.Column(db.String(150), nullable=False)     # TO: whom to connect
    contact_phone = db.Column(db.String(20), nullable=True)
    description = db.Column(db.Text, nullable=True)               # purpose: what to talk about
    # linked person (info only): an ERP user, or anyone else by name
    linked_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    linked_name = db.Column(db.String(150), nullable=True)
    remind_at = db.Column(db.DateTime, nullable=False)            # when (UTC)

    status = db.Column(db.String(20), nullable=False, default="OPEN")  # OPEN | DONE | CANCELLED
    update_note = db.Column(db.Text, nullable=True)               # what happened in the talk
    done_at = db.Column(db.DateTime, nullable=True)
    parent_id = db.Column(db.Integer, db.ForeignKey("connect_todo.id", ondelete="SET NULL"), nullable=True)

    reminded_before_at = db.Column(db.DateTime, nullable=True)
    reminded_on_time_at = db.Column(db.DateTime, nullable=True)

    is_deleted = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, server_default=db.func.now())
    updated_at = db.Column(db.DateTime, nullable=True)

    __table_args__ = (
        db.CheckConstraint("status IN ('OPEN', 'DONE', 'CANCELLED')", name="ck_connect_todo_status"),
        db.Index("ix_connect_todo_due", "status", "remind_at"),
    )

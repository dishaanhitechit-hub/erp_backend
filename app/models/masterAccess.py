"""Master ID: who entered whose account, and what was changed while inside.

Rows are only ever added; the end time and result are the only things filled in later.
All times are UTC (naive), like the other created_at columns.
"""
from datetime import datetime, timezone

from app.extensions import db

MASTER_ROLE = "master"


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class MasterSession(db.Model):
    """One visit of a master user into another user's account."""
    __tablename__ = "master_sessions"

    id = db.Column(db.Integer, primary_key=True)
    master_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    target_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    # login of the master that opened this visit: logging it out closes the visit
    parent_sid = db.Column(db.String(36), nullable=False, index=True)
    started_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)
    expires_at = db.Column(db.DateTime, nullable=False)
    ended_at = db.Column(db.DateTime)
    end_reason = db.Column(db.String(20))      # returned | switched | logout
    ip_address = db.Column(db.String(100))
    user_agent = db.Column(db.String(300))

    master = db.relationship("User", foreign_keys=[master_user_id])
    target = db.relationship("User", foreign_keys=[target_user_id])


class MasterSessionAction(db.Model):
    """One change (or refused change) made while inside. Written BEFORE the change runs."""
    __tablename__ = "master_session_actions"

    id = db.Column(db.Integer, primary_key=True)
    session_id = db.Column(db.Integer, db.ForeignKey("master_sessions.id"), nullable=False, index=True)
    at = db.Column(db.DateTime, nullable=False, default=utcnow)
    method = db.Column(db.String(10), nullable=False)
    path = db.Column(db.String(300), nullable=False)
    blocked = db.Column(db.Boolean, nullable=False, default=False)
    status_code = db.Column(db.Integer)        # empty = the request never finished
    record_id = db.Column(db.String(50))       # id of a newly made record, when the answer gives one

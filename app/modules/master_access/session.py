"""Tokens of the Master ID.

A master's own login token carries role "master" and lasts MASTER_LOGIN_HOURS.
Entering a user gives a token whose identity IS that user, with the same claims as their own
login, plus:
    msid  id of the master_sessions row
    mby   user id of the real person (the master)
    mpw   mark of the master's password
`visit_over` runs on every check of such a token (app/utils/login_token.py), so ending the visit,
logging the master out, switching the master off or changing its password works at once.
"""
import os
from datetime import timedelta

from flask import request
from flask_jwt_extended import get_jwt

from app.extensions import db
from app.models.masterAccess import MASTER_ROLE, MasterSession, utcnow
from app.utils.login_token import password_mark

LOGIN_HOURS = int(os.getenv("MASTER_LOGIN_HOURS") or 12)
VISIT_MINUTES = int(os.getenv("MASTER_VISIT_MINUTES") or 60)


def claims():
    """Claims of this request's checked token, or {}."""
    try:
        return get_jwt() or {}
    except RuntimeError:       # no token checked in this request
        return {}


def is_visit():
    """True while a master is inside another user's account."""
    return bool(claims().get("msid"))


def is_master_user(user):
    return bool(user and user.global_role and user.global_role.name == MASTER_ROLE)


def visit_over(payload, target_role):
    """True when a visit token must no longer work. app/utils/login_token.py has already checked
    the visited user (still active, same password and role)."""
    from app.models.tokenBlocklist import TokenBlocklist
    from app.models.user import User
    visit = db.session.get(MasterSession, payload["msid"])
    if (visit is None or visit.ended_at or visit.expires_at <= utcnow()
            or str(visit.target_user_id) != str(payload.get("sub")) or target_role == MASTER_ROLE):
        return True
    master = db.session.get(User, visit.master_user_id)
    if not is_master_user(master) or not master.is_active or payload.get("mpw") != password_mark(master.password_hash):
        return True
    return TokenBlocklist.query.filter_by(jti=visit.parent_sid).first() is not None


def carry_over():
    """(extra claims, expires_delta) for a token made from this request's token, e.g. on
    choosing a project: a visit stays a visit and is not made longer."""
    c = claims()
    if not c.get("msid"):
        return {}, None
    visit = db.session.get(MasterSession, c["msid"])
    left = max(visit.expires_at - utcnow(), timedelta(seconds=1))
    return {k: c.get(k) for k in ("msid", "mby", "mpw")}, left


def client_ip():
    ip = request.remote_addr or ""
    forwarded = request.headers.get("X-Forwarded-For", "").strip()
    return (f"{forwarded} (via {ip})" if forwarded else ip)[:100]


def end_visits(reason, *conditions):
    """Mark open visits as ended (does not commit). Visits past their time are left as they are."""
    now = utcnow()
    MasterSession.query.filter(
        MasterSession.ended_at.is_(None), MasterSession.expires_at > now, *conditions,
    ).update({"ended_at": now, "end_reason": reason}, synchronize_session=False)


def close_on_logout(c):
    """Logging out closes the visit(s) that belong to this login (does not commit)."""
    if c.get("msid"):
        end_visits("logout", MasterSession.id == c["msid"])
    elif c.get("role") == MASTER_ROLE:
        end_visits("logout", MasterSession.parent_sid == c.get("sid"))

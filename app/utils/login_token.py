"""The login token: how it is made, when it ends, and when it stops early.

* Every login ends on Sunday night (WEEK_END, India time), when nobody is at work.
* It stops at once when the user is deactivated or deleted, the password or role is changed, or
  the user logs out. Logging out ends every token of that login, also those of other projects
  opened with it ("sid").
* A Master ID login, and its visit into someone's account, is shorter (app/modules/master_access).
* An HR login (app/modules/hr/access.py) has its own password: changing that one ends it, changing the
  normal one does not. It also stops when the user's HR or Payroll tick changes.
* Checking costs one database query per request, however often the request asks.
"""
import hashlib
import hmac
import uuid
from datetime import datetime, time, timedelta, timezone

from flask import request
from flask_jwt_extended import create_access_token

from app.extensions import db

IST = timezone(timedelta(hours=5, minutes=30))
WEEK_END = time(23, 30)                 # on Sunday
SHORTEST = timedelta(hours=12)          # a login made on Sunday afternoon or later runs to the next one
_SEEN = "erp.login"                     # this request's answer, in request.environ


def time_left(now=None):
    now = (now or datetime.now(timezone.utc)).astimezone(IST)
    end = datetime.combine(now.date() + timedelta(days=6 - now.weekday()), WEEK_END, IST)
    if end - now < SHORTEST:
        end += timedelta(days=7)
    return end - now


def password_mark(password_hash):
    """Changes when the password does; says nothing about the password."""
    return hashlib.sha256((password_hash or "").encode()).hexdigest()[:20]


def issue(user, claims, sid=None, lasts=None):
    password_hash = user.hr_password_hash if claims.get("hr") else user.password_hash
    return create_access_token(
        identity=str(user.id),
        expires_delta=min(lasts, time_left()) if lasts else time_left(),
        additional_claims={**claims, "pwm": password_mark(password_hash), "sid": sid or str(uuid.uuid4())},
    )


def is_revoked(payload):
    seen = request.environ.get(_SEEN) if request else None
    if seen and seen["jti"] == payload.get("jti"):
        return seen["revoked"]
    revoked, role = _look_up(payload)
    if not revoked and payload.get("msid"):     # a Master ID inside this user's account
        from app.modules.master_access.session import visit_over
        revoked = visit_over(payload, role)
    if request:
        request.environ[_SEEN] = {"jti": payload.get("jti"), "revoked": revoked, "role": role,
                                  "id": str(payload.get("sub"))}
    return revoked


def _look_up(payload):
    from app.models.role import Role
    from app.models.tokenBlocklist import TokenBlocklist
    from app.models.user import User
    try:
        user_id = int(payload.get("sub"))
    except (TypeError, ValueError):
        return True, None
    ended = [x for x in (payload.get("jti"), payload.get("sid")) if x]
    row = (
        db.session.query(User.is_active, User.password_hash, Role.name, User.hr_access, User.hr_payroll,
                         User.hr_password_hash,
                         db.session.query(TokenBlocklist.id).filter(TokenBlocklist.jti.in_(ended)).exists())
        .select_from(User).outerjoin(Role, User.global_role_id == Role.id)
        .filter(User.id == user_id).first()
    )
    if row is None:
        return True, None
    active, password_hash, role, hr_access, hr_payroll, hr_password_hash, logged_out = row
    from app.modules.hr.access import over
    if logged_out or active is False or over(payload, hr_access, hr_payroll):
        return True, None
    # logins made before this check existed carry no mark: they end with the change of the secret
    mark = payload.get("pwm")
    if payload.get("hr"):
        password_hash = hr_password_hash
    if mark and (not hmac.compare_digest(mark, password_mark(password_hash))
                 or ("role" in payload and payload["role"] != role)):
        return True, None
    return False, role


def role_in_this_request(user_id):
    """(True, role) when the role of this user was already read while checking the login."""
    seen = request.environ.get(_SEEN) if request else None
    if seen and not seen["revoked"] and seen["id"] == str(user_id):
        return True, seen["role"]
    return False, None

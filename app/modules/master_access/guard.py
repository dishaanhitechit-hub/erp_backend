"""Request guard for master tokens (registered once in create_app).

* a master who has not entered anyone can only use the master screens;
* inside someone's account, writes are checked against policy.py and recorded.

The record is written before the change runs, on its own connection: if it cannot be saved the
change is refused, so nothing is done as someone else without a trace.
"""
import logging

from flask import g, request
from flask_jwt_extended import verify_jwt_in_request

from app.extensions import db
from app.middleware.project_guard import WRITE_METHODS
from app.models.masterAccess import MASTER_ROLE, MasterSessionAction, utcnow
from app.modules.master_access import policy
from app.modules.master_access.session import claims
from app.response import res

log = logging.getLogger("erp.master_access")


def _claims():
    if "_jwt_extended_jwt" not in g:      # the guest guard has normally checked the token already
        try:
            verify_jwt_in_request(optional=True)
        except Exception:                 # bad token: the route's own check answers 401
            return {}
    return claims()


def _record(**values):
    with db.engine.begin() as conn:
        return conn.execute(MasterSessionAction.__table__.insert()
                            .values(at=utcnow(), **values)
                            .returning(MasterSessionAction.__table__.c.id)).scalar()


def _new_record_id(response):
    if not response.is_json or response.direct_passthrough:
        return None
    body = response.get_json(silent=True)
    data = body.get("data") if isinstance(body, dict) else None
    row = data[0] if isinstance(data, list) and data else data
    rid = row.get("id") if isinstance(row, dict) else None
    return str(rid)[:50] if isinstance(rid, (int, str)) else None


def register_master_guard(app):

    @app.before_request
    def _master_guard():
        if request.method == "OPTIONS":
            return None
        c = _claims()
        path = request.path.rstrip("/") or "/"

        if not c.get("msid"):
            if c.get("role") == MASTER_ROLE and not policy.master_may_call(path):
                return res("Choose a user from the list first", code=403)
            return None

        if request.method not in WRITE_METHODS or policy.is_lookup(path) \
                or path in ("/auth/logout", "/master-access/leave"):
            return None
        if policy.is_quiet(path):
            return res("ok")

        why = policy.blocked_reason(path)
        try:
            action_id = _record(session_id=c["msid"], method=request.method, path=path[:300],
                                blocked=bool(why), status_code=403 if why else None)
        except Exception:
            log.exception("Could not record a change made by master user %s", c.get("mby"))
            return res("This change could not be recorded, so it was not made. Please try again.", code=503)
        if why:
            return res(f"{why} are blocked while you are inside someone else's account", code=403)
        g._master_action_id = action_id
        return None

    @app.after_request
    def _master_result(response):
        action_id = g.pop("_master_action_id", None)
        if action_id:
            t = MasterSessionAction.__table__
            try:
                with db.engine.begin() as conn:
                    conn.execute(t.update().where(t.c.id == action_id).values(
                        status_code=response.status_code, record_id=_new_record_id(response)))
            except Exception:
                log.exception("Could not save the result of master action %s", action_id)
        return response

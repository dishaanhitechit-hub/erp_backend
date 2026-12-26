import logging
from datetime import datetime, timedelta, timezone

from flask import request
from flask_jwt_extended import get_jwt, get_jwt_identity
from sqlalchemy import func
from sqlalchemy.orm import joinedload

from app.extensions import db
from app.models.masterAccess import MASTER_ROLE, MasterSession, MasterSessionAction, utcnow
from app.models.user import User
from app.modules.master_access import session as ms
from app.response import res
from app.utils.login_token import issue, password_mark

log = logging.getLogger("erp.master_access")


def _iso(ts):
    return ts.isoformat(timespec="seconds") + "Z" if ts else None


def _designations(user_ids):
    """{user_id: "Site Engineer, Store Keeper"} from HR's employee record, else the project roles."""
    from app.models.designation import Designation
    from app.models.project_role import ProjectUserRole
    from app.modules.hr.employee import user_link
    out = {}
    rows = (db.session.query(ProjectUserRole.user_id, Designation.name)
            .join(Designation, Designation.id == ProjectUserRole.designation_id)
            .filter(ProjectUserRole.user_id.isnot(None)).distinct().order_by(Designation.name).all())
    for uid, name in rows:
        out.setdefault(uid, []).append(name)
    out = {uid: ", ".join(names) for uid, names in out.items()}
    for uid, emp in user_link.links_by_user(user_ids).items():
        if emp.designation:
            out[uid] = emp.designation
    return out


def list_users():
    users = User.query.options(joinedload(User.global_role)).order_by(func.lower(User.username), User.id).all()
    users = [u for u in users if not ms.is_master_user(u)]
    names = _designations([u.id for u in users])
    return res("Users fetched", [{
        "id": u.id,
        "name": u.username,
        "loginUserName": u.login_username,
        "empCode": u.emp_code,
        "role": u.global_role.name if u.global_role else None,
        "designation": names.get(u.id),
        "active": bool(u.is_active),
    } for u in users])


def enter_user(user_id):
    try:
        target = db.session.get(User, int(user_id))
    except (TypeError, ValueError):
        return res("Choose a user", code=400)
    if not target:
        return res("User not found", code=404)
    if ms.is_master_user(target):
        return res("A master ID cannot enter another master ID", code=403)
    if not target.is_active:
        return res("This user is inactive, so their account cannot be entered", code=400)

    mine = get_jwt()
    master_id = int(get_jwt_identity())
    now = utcnow()
    expires = now + timedelta(minutes=ms.VISIT_MINUTES)
    if mine.get("exp"):
        expires = min(expires, datetime.fromtimestamp(mine["exp"], timezone.utc).replace(tzinfo=None))

    ms.end_visits("switched", MasterSession.parent_sid == mine["sid"])
    visit = MasterSession(
        master_user_id=master_id, target_user_id=target.id, parent_sid=mine["sid"],
        started_at=now, expires_at=expires, ip_address=ms.client_ip(),
        user_agent=(request.user_agent.string or "")[:300],
    )
    db.session.add(visit)
    db.session.flush()

    role = target.global_role.name if target.global_role else None
    token = issue(target, {
        "username": target.login_username, "role": role, "msid": visit.id, "mby": master_id,
        "mpw": password_mark(db.session.get(User, master_id).password_hash),
    }, lasts=expires - now)
    db.session.commit()
    log.warning("Master user %s entered user %s (visit %s)", master_id, target.id, visit.id)

    from app.modules.hr.employee import personal
    return res("Entered", [{
        "token": token,
        **personal.as_json(personal.holder(target)),
        "id": target.id,
        "username": target.username,
        "loginUserName": target.login_username,
        "role": role,
        "visitId": visit.id,
        "expiresAt": _iso(expires),
    }])


def leave():
    """Back to the user list. Works with the visit's token or the master's own."""
    c = get_jwt()
    if c.get("msid"):
        ms.end_visits("returned", MasterSession.id == c["msid"])
    elif c.get("role") == MASTER_ROLE:
        ms.end_visits("returned", MasterSession.parent_sid == c.get("sid"))
    else:
        return res("Access denied", code=403)
    db.session.commit()
    return res("Back to your master ID")


def list_visits(limit=200):
    counts = dict(db.session.query(MasterSessionAction.session_id, func.count())
                  .group_by(MasterSessionAction.session_id).all())
    visits = (MasterSession.query.options(joinedload(MasterSession.master), joinedload(MasterSession.target))
              .order_by(MasterSession.id.desc()).limit(limit).all())
    now = utcnow()

    def row(v):
        ran_out = not v.ended_at and v.expires_at <= now
        return {
            "id": v.id,
            "masterName": v.master.username,
            "userName": v.target.username,
            "userLogin": v.target.login_username,
            "startedAt": _iso(v.started_at),
            "endedAt": _iso(v.expires_at if ran_out else v.ended_at),
            "endReason": "time_over" if ran_out else v.end_reason,
            "ip": v.ip_address,
            "changes": counts.get(v.id, 0),
        }
    return res("Visits fetched", [row(v) for v in visits])


def list_actions(visit_id):
    rows = MasterSessionAction.query.filter_by(session_id=visit_id).order_by(MasterSessionAction.id).all()
    return res("Changes fetched", [{
        "id": a.id, "at": _iso(a.at), "method": a.method, "path": a.path,
        "blocked": a.blocked, "statusCode": a.status_code, "recordId": a.record_id,
    } for a in rows])

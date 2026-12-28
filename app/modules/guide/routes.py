# app/modules/guide/routes.py
"""
Page guide (F1) — /guide

  POST /guide/feedback          any logged-in user: { guideId, route, item, helpful, comment }
  GET  /guide/feedback/summary  super admin: per guide / item counts + latest comments

The guide text itself lives in the frontend (src/config/guides/*), so this
module only stores the "Was this helpful?" answers.
"""

from flask import Blueprint, request, g
from sqlalchemy import func, case

from app.extensions import db
from app.middleware.auth_middleware import login_required
from app.models.guideFeedback import GuideFeedback
from app.models.user import User
from app.response import res
from app.utils.date_utils import created_ts_db

guide_bp = Blueprint("guide", __name__)

MAX_COMMENT = 2000


def _uid():
    return g.current_user.get("id")


def _is_super(uid):
    u = User.query.get(uid) if uid else None
    return bool(u and u.global_role and u.global_role.name == "super_admin")


def _clip(v, n):
    v = (v or "").strip() if isinstance(v, str) else ""
    return v[:n] or None


@guide_bp.route("/feedback", methods=["POST"])
@login_required
def add_feedback():
    body = request.get_json(silent=True) or {}
    guide_id = _clip(body.get("guideId"), 80)
    helpful = body.get("helpful")
    if not guide_id or not isinstance(helpful, bool):
        return res("guideId and helpful (true/false) are required", None, 400)

    row = GuideFeedback(
        guide_id=guide_id,
        route=_clip(body.get("route"), 255),
        item=_clip(body.get("item"), 200),
        helpful=helpful,
        comment=_clip(body.get("comment"), MAX_COMMENT),
        user_id=_uid(),
    )
    db.session.add(row)
    db.session.commit()
    return res("Thanks for the feedback", {"id": row.id}, 201)


@guide_bp.route("/feedback/summary", methods=["GET"])
@login_required
def feedback_summary():
    if not _is_super(_uid()):
        return res("You don't have permission for this", None, 403)

    rows = (
        db.session.query(
            GuideFeedback.guide_id,
            GuideFeedback.item,
            func.sum(case((GuideFeedback.helpful.is_(True), 1), else_=0)).label("yes"),
            func.sum(case((GuideFeedback.helpful.is_(False), 1), else_=0)).label("no"),
        )
        .group_by(GuideFeedback.guide_id, GuideFeedback.item)
        .order_by(func.sum(case((GuideFeedback.helpful.is_(False), 1), else_=0)).desc())
        .all()
    )
    comments = (
        db.session.query(GuideFeedback, User.username)
        .outerjoin(User, User.id == GuideFeedback.user_id)
        .filter(GuideFeedback.comment.isnot(None))
        .order_by(GuideFeedback.id.desc())
        .limit(100)
        .all()
    )
    return res("ok", {
        "items": [
            {"guideId": r.guide_id, "item": r.item, "yes": int(r.yes or 0), "no": int(r.no or 0)}
            for r in rows
        ],
        "comments": [
            {
                "guideId": f.guide_id, "route": f.route, "item": f.item, "helpful": f.helpful,
                "comment": f.comment, "user": name, "createdTs": created_ts_db(f.created_at),
            }
            for f, name in comments
        ],
    })

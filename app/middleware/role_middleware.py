# app/middleware/role_middleware.py

from flask_jwt_extended import get_jwt_identity
from functools import wraps
from flask import g

from app.extensions import db


def role_of(user_id):
    """The user's role right now, or None for a deactivated login. Read from the database, not from
    the token: a token keeps the role the user had when they logged in."""
    from app.models.role import Role
    from app.models.user import User
    if not user_id:
        return None
    from app.utils.login_token import role_in_this_request
    known, role = role_in_this_request(user_id)
    if known:
        return role
    return (db.session.query(Role.name).join(User, User.global_role_id == Role.id)
            .filter(User.id == int(user_id), User.is_active.isnot(False)).scalar())


def _require(roles, message):
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            user_id = get_jwt_identity()
            role = role_of(user_id)
            if role not in roles:
                return {"msg": message}, 403

            g.current_user = {
                "id": user_id,
                "role": role
            }

            return fn(*args, **kwargs)
        return wrapper
    return decorator


def require_super_admin(fn):
    return _require(("super_admin",), "Access denied")(fn)


def require_admin(fn):
    # allow both admin + super_admin
    return _require(("admin", "super_admin"), "Admin access denied")(fn)

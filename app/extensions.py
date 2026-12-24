from flask_sqlalchemy import SQLAlchemy
from flask_jwt_extended import JWTManager
from flask_bcrypt import Bcrypt
from flask_migrate import Migrate

db = SQLAlchemy()
jwt = JWTManager()
bcrypt = Bcrypt()
migrate = Migrate()


@jwt.token_in_blocklist_loader
def check_if_token_revoked(jwt_header, jwt_payload):
    from app.utils.login_token import is_revoked
    return is_revoked(jwt_payload)


# Always 401: the screens answer a 401 by opening the login page. (The library's own answer to a
# token signed with an old secret is 422, which would leave people on a page full of errors.)
def _login_again(*_):
    message = "Your login has ended. Please log in again."
    return {"msg": message, "message": message, "data": []}, 401


jwt.expired_token_loader(_login_again)
jwt.revoked_token_loader(_login_again)
jwt.invalid_token_loader(_login_again)

# Every document needs a print id (…_uuid) for its print page / PDF link.
# If a save path forgets to set one, fill it in here.
import uuid as _uuid
from sqlalchemy import event as _event


@_event.listens_for(db.Model, "before_insert", propagate=True)
def _fill_print_uuid(mapper, connection, target):
    for col in mapper.columns:
        if col.key.endswith("_uuid") and col.type.python_type is str and not getattr(target, col.key, None):
            setattr(target, col.key, str(_uuid.uuid4()))

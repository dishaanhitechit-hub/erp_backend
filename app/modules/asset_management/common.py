"""Errors, parsing and small helpers shared by the asset management services."""
from datetime import datetime
from decimal import Decimal, InvalidOperation
from functools import wraps

from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.extensions import db
from app.response import res


class AssetError(Exception):
    """A business-rule failure: rolled back and answered as JSON (default 400)."""

    def __init__(self, msg, code=400):
        super().__init__(msg)
        self.msg, self.code = msg, code


def wrap(fn):
    """AssetError → JSON; anything unexpected → rollback + 500."""
    @wraps(fn)
    def inner(*a, **kw):
        try:
            return fn(*a, **kw)
        except AssetError as e:
            db.session.rollback()
            return res(e.msg, [], e.code)
        except IntegrityError as e:
            db.session.rollback()
            text = str(getattr(e, "orig", e))
            if "ck_asset_position_qty" in text:
                return res("Not enough quantity — someone else moved these assets just now. Refresh and retry.", [], 409)
            if "uq_asset_unit_serial" in text:
                return res("This serial number is already used by another unit of this asset code", [], 409)
            return res("Database rule failed: " + text.splitlines()[0][:200], [], 409)
        except SQLAlchemyError as e:
            db.session.rollback()
            return res(type(e).__name__ + ": database error", [], 500)
        except Exception as e:  # noqa: BLE001
            db.session.rollback()
            return res(str(e), [], 500)
    return inner


def d(val):
    if val is None or val == "":
        return Decimal("0")
    return Decimal(str(val))


def parse_qty(val, field="qty"):
    try:
        q = Decimal(str(val).strip())
    except (InvalidOperation, ValueError, AttributeError):
        raise AssetError(f"{field} must be a number")
    if q <= 0:
        raise AssetError(f"{field} must be more than 0")
    if q != q.quantize(Decimal("0.001")):
        raise AssetError(f"{field} allows at most 3 decimals")
    return q


def parse_money(val, field):
    if val in (None, ""):
        return None
    try:
        v = Decimal(str(val).strip())
    except (InvalidOperation, ValueError):
        raise AssetError(f"{field} must be a number")
    if v < 0:
        raise AssetError(f"{field} cannot be negative")
    return v


def parse_date(val, field, required=False):
    if val in (None, ""):
        if required:
            raise AssetError(f"{field} is required")
        return None
    try:
        return datetime.strptime(str(val).strip()[:10], "%Y-%m-%d").date()
    except ValueError:
        raise AssetError(f"{field} must be YYYY-MM-DD")


def whole(qty, what):
    """INDIVIDUAL assets are counted in whole units."""
    if qty != qty.to_integral_value():
        raise AssetError(f"{what}: individually tracked assets need a whole-number quantity")
    return int(qty)


def f(v):
    return float(v) if v is not None else None


def iso(v):
    return v.isoformat() if v else None


def ts(v):
    return v.strftime("%Y-%m-%d %H:%M") if v else None


def uid(user_id):
    try:
        return int(user_id)
    except (TypeError, ValueError):
        raise AssetError("Invalid user", 401)


def asset_names(codes):
    """{asset code: asset name}, read once."""
    from app.models.asset import Asset
    codes = {c for c in codes if c}
    return dict(db.session.query(Asset.asset_code, Asset.asset_name).filter(Asset.asset_code.in_(codes)).all()) \
        if codes else {}


def usernames(ids):
    """{user id: username} for a list screen, read once."""
    from app.models.user import User
    ids = {i for i in ids if i}
    return dict(db.session.query(User.id, User.username).filter(User.id.in_(ids)).all()) if ids else {}


def next_no(model, col, prefix, lock_key, width=4):
    """PREFIX0001-style number, serialised with a transaction advisory lock."""
    db.session.execute(db.text(f"SELECT pg_advisory_xact_lock({lock_key})"))
    last = db.session.query(getattr(model, col)).filter(getattr(model, col).like(f"{prefix}%")) \
        .order_by(model.id.desc()).first()
    num = 0
    if last:
        try:
            num = int(last[0][len(prefix):])
        except ValueError:
            num = 0
    return f"{prefix}{num + 1:0{width}d}"


# advisory lock keys (any fixed numbers unique in this app)
LOCK_BATCH_NO = 74_120_001
LOCK_OPENING_NO = 74_120_002
LOCK_TAG_BASE = 74_130_000          # + hash of the tag prefix
LOCK_LOAN_NO = 74_120_003
LOCK_RETURN_NO = 74_120_004
LOCK_RECEIPT_NO = 74_120_005
LOCK_INCIDENT_NO = 74_120_006
LOCK_CUSTODY_NO = 74_120_007
LOCK_MAINT_NO = 74_120_008
LOCK_DISPOSAL_NO = 74_120_009

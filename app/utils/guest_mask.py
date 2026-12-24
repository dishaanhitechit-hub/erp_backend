"""GUEST users: never send the company's identity or anyone's contact details.

Registered once in create_app(). For a request whose logged-in user has the
global role ``guest``:

* JSON responses: every string is run through ``mask_text`` (company name,
  website, GSTIN/PAN, address, signatory, any phone number or email), and
  contact / company fields (by key) are masked whole.
* Company files (PAN / GSTN scans) and server-made documents (PDF, DOCX,
  XLSX…) are refused with 403: they can't be masked.
* Writes that carry masked text back (``XXXXXXXX``) are refused, so a guest
  editing a record can't overwrite the real phone / email with the mask.

The frontend has the same rules (src/lib/guestMask.js) for its own static text.
"""
import json
import re
import time

from flask import g, request

GUEST_ROLE = "guest"
MASK = "XXXXXXXX"

_RULES = [
    (re.compile(r"(https?://)?(www\.)?dishaan[\w-]*\.[a-z.]+", re.I), "www.XXXXXXXX.com"),
    (re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+"), "XXXXXXXX@XXXX.com"),
    (re.compile(r"dishaan[\s-]*hi[\s-]*tech(\s*\(india\))?(\s*(pvt\.?|private))?(\s*(ltd\.?|limited))?", re.I), MASK),
    (re.compile(r"dishaan\w*", re.I), MASK),
    (re.compile(r"19AAGCD1136P1ZC", re.I), "XXXXXXXXXXXXXXX"),
    (re.compile(r"AAGCD1136P", re.I), "XXXXXXXXXX"),
    (re.compile(r"narayan\s*pakuria\s*uttarpara", re.I), MASK),
    (re.compile(r"kolaghat", re.I), MASK),
    (re.compile(r"\b721\s?151\b"), "XXXXXX"),
    (re.compile(r"biswajit\s+dinda", re.I), "XXXXXXXX XXXXX"),
    (re.compile(r"(\+?91[\s-]?)?(?<!\d)[6-9]\d{4}[\s-]?\d{5}(?!\d)"), "XXXXXXXXXX"),
]
_QUICK = re.compile(r"dishaan|@|\d{5}|AAGCD|pakuria|kolaghat|721|biswajit", re.I)
_URL = re.compile(r"^(https?://|/)\S*$", re.I)

# keys (lower-cased, "_" removed) whose whole value is hidden
_HIDE_KEYS = {
    "companyname", "registeredaddress", "corporateaddress", "pan", "gstn", "gstin",
    "companygstin", "companygstn", "companypan", "companyaddress",
    "contactperson", "contactnumber", "whatsappnumber", "wpmobile", "mobile",
    "mobileno", "mobilenumber", "phone", "phoneno", "phonenumber", "email",
    "emailid", "panurl", "gstnurl", "dateofbirth",
}

# server-made files: can't be masked, so guests don't get them
_FILE_TYPES = (
    "application/pdf",
    "application/vnd.openxmlformats",
    "application/vnd.ms-excel",
    "application/msword",
    "text/csv",
)
_BLOCKED_PATHS = ("/compny/uploads/company/",)


def mask_text(text):
    if not text or not isinstance(text, str) or not _QUICK.search(text):
        return text
    if _URL.match(text) and "dishaan" not in text.split("/", 3)[2 if text.startswith("http") else 0].lower():
        return text  # media / API links: keep them working
    for rx, rep in _RULES:
        text = rx.sub(rep, text)
    return text


def _hide(value):
    if value is None or value == "":
        return value
    if isinstance(value, str):
        return None if _URL.match(value) else MASK
    if isinstance(value, (int, float)):
        return MASK
    return mask_value(value)


def mask_value(value):
    if isinstance(value, str):
        return mask_text(value)
    if isinstance(value, list):
        return [mask_value(v) for v in value]
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            key = str(k).replace("_", "").lower()
            out[k] = _hide(v) if key in _HIDE_KEYS else mask_value(v)
        return out
    return value


# ── who is a guest ──────────────────────────────────────────────────
_role_cache = {}          # user_id -> (role, expires_at)
_ROLE_TTL = 60


def _role_of(user_id):
    hit = _role_cache.get(user_id)
    now = time.monotonic()
    if hit and hit[1] > now:
        return hit[0]
    from app.extensions import db
    from sqlalchemy import text
    row = db.session.execute(
        text("SELECT r.name FROM users u LEFT JOIN roles r ON r.id = u.global_role_id WHERE u.id = :id"),
        {"id": user_id},
    ).first()
    role = row[0] if row else None
    _role_cache[user_id] = (role, now + _ROLE_TTL)
    return role


def is_guest_request():
    """True when the request's token belongs to a guest. Cached on g."""
    if "_is_guest" in g:
        return g._is_guest
    result = False
    try:
        from flask_jwt_extended import verify_jwt_in_request, get_jwt, get_jwt_identity
        if verify_jwt_in_request(optional=True):
            # project tokens don't carry the role claim: read it from the DB
            role = get_jwt().get("role") or _role_of(int(get_jwt_identity()))
            result = role == GUEST_ROLE
    except Exception:
        result = False
    g._is_guest = result
    return result


def _has_mask(value):
    if isinstance(value, str):
        return "XXXXXXXX" in value
    if isinstance(value, list):
        return any(_has_mask(v) for v in value)
    if isinstance(value, dict):
        return any(_has_mask(v) for v in value.values())
    return False


def register_guest_mask(app):
    from app.response import res

    @app.before_request
    def _guest_guard():
        if request.method == "OPTIONS" or not is_guest_request():
            return None
        if request.path.startswith(_BLOCKED_PATHS):
            return res("Not available for guest users", [], 403)
        if request.method in ("POST", "PUT", "PATCH"):
            body = request.get_json(silent=True)
            form = request.form.to_dict() if request.form else None
            if _has_mask(body) or _has_mask(form):
                return res("Masked values can't be saved — enter the real value or leave it blank", [], 400)
        return None

    @app.after_request
    def _guest_mask(response):
        if request.method == "OPTIONS" or not is_guest_request():
            return response
        ctype = (response.mimetype or "").lower()
        disposition = response.headers.get("Content-Disposition", "")
        if ctype.startswith(_FILE_TYPES) or "attachment" in disposition.lower() and not ctype.startswith("image/"):
            response.direct_passthrough = False
            response.set_data(json.dumps({"message": "Downloads are not available for guest users", "data": []}))
            response.status_code = 403
            response.mimetype = "application/json"
            response.headers.pop("Content-Disposition", None)
            return response
        if response.direct_passthrough or not response.is_json:
            if ctype in ("text/html", "text/plain") and not response.direct_passthrough:
                response.set_data(mask_text(response.get_data(as_text=True)))
            return response
        body = response.get_json(silent=True)
        if body is None:
            return response
        response.set_data(json.dumps(mask_value(body), default=str))
        return response

# app/modules/auth/service.py

import hashlib
import secrets
from datetime import timedelta
from app.models.user import User
from app.models.masterAccess import MASTER_ROLE
from app.models.tokenBlocklist import TokenBlocklist
from app.extensions import db
from app.response import res
from flask_jwt_extended import get_jwt
from app.modules.auth import otp_store
from app.modules.master_access.session import LOGIN_HOURS, close_on_logout, is_master_user
from app.modules.communication.whatsapp_service import send_otp
from app.utils import runtime_store
from app.utils.background import run_in_background
from app.utils.login_token import issue

# Password-reset tokens (after a correct OTP) are kept in the shared store so
# every worker knows them. They used to live forever in one worker's memory;
# they now expire after RESET_TOKEN_TTL seconds.
RESET_TOKEN_TTL = 15 * 60

# Guessing limits, per login (not per IP: a whole office shares one IP).
LIMIT_WINDOW = 15 * 60
LOGIN_MAX_TRIES = 10   # wrong passwords in LIMIT_WINDOW; a correct one clears the count
OTP_MAX_REQUESTS = 3   # reset codes sent in LIMIT_WINDOW


def _login_key(user_id):
    return f"rl:login:{user_id}"


def _digest(value):
    """Short fixed-size key for text typed by the visitor."""
    return hashlib.sha256(value.encode()).hexdigest()[:40]


def _too_many(message, wait):
    minutes = max(1, -(-wait // 60))
    return res(f"{message} Try again in {minutes} minute{'' if minutes == 1 else 's'}.", [], 429)


def logout_user():
    # the whole login, with the tokens of every project opened from it
    login = get_jwt().get("sid") or get_jwt().get("jti")
    try:
        close_on_logout(get_jwt())      # Master ID: also ends the visit into someone's account
        db.session.add(TokenBlocklist(jti=login))
        db.session.commit()
        return res("Logged out successfully", [])
    except Exception:
        db.session.rollback()
        return res("Logout failed", [], code=500)


def _users_for_identifier(identifier: str):
    """Users with this login_username or mobile / wp_mobile number (a number can be shared)."""
    from sqlalchemy import or_
    clean = identifier.strip().replace(" ", "").replace("-", "")
    is_mobile = (
        (clean.isdigit() and len(clean) in (10, 12))
        or (clean.startswith("+91") and clean[3:].isdigit() and len(clean[3:]) == 10)
    )
    if is_mobile:
        if clean.startswith("+91"):
            digits = clean[3:]
        elif clean.startswith("91") and len(clean) == 12:
            digits = clean[2:]
        else:
            digits = clean
        return User.query.filter(
            or_(
                User.mobile == digits,
                User.mobile == "+91" + digits,
                User.wp_mobile == digits,
                User.wp_mobile == "+91" + digits,
            )
        ).all()
    return User.query.filter_by(login_username=identifier.strip()).all()


def _hr_user(identifier):
    """The HR person whose HR mail ID this is, or None."""
    from app.modules.hr.access import user_by_mail
    return user_by_mail(identifier)


def _check_login(identifier, password):
    """(user, is HR login, wait): the user whose password this is, or None. wait > 0 = too many wrong tries."""
    hr_user = _hr_user(identifier)
    if hr_user:
        key = f"rl:login-hr:{hr_user.id}"
        allowed, wait = runtime_store.hit_rate(key, LOGIN_MAX_TRIES, LIMIT_WINDOW)
        if allowed and hr_user.check_hr_password(password):
            runtime_store.release(key)
            return hr_user, True, 0
        return None, True, wait
    users = _users_for_identifier(identifier)
    if not users:
        # counted the same way, so the answer does not tell which logins exist
        _, wait = runtime_store.hit_rate(f"rl:login-x:{_digest(identifier.strip())}", LOGIN_MAX_TRIES, LIMIT_WINDOW)
        return None, False, wait

    waits = []
    for user in users:
        # Counted before the password is checked, so tries sent at the same moment count too.
        # By user id, so login name and mobile number share one count.
        allowed, wait = runtime_store.hit_rate(_login_key(user.id), LOGIN_MAX_TRIES, LIMIT_WINDOW)
        waits.append(wait)
        if allowed and user.check_password(password):
            runtime_store.release(_login_key(user.id))
            return user, False, 0
    return None, False, min(waits)   # 0 when at least one of them could still be tried


def login_user(loginUserName, password, hr_screens=False):
    user, as_hr, wait = _check_login(str(loginUserName or ""), str(password or ""))

    if wait:
        return _too_many("Too many wrong passwords.", wait)
    if not user:
        return res ("Invalid Credential", code = 401)
    if user.is_active is False:
        return res("This login is deactivated. Please contact your admin.", code=401)

    from app.modules.hr import access
    if as_hr and not hr_screens:        # the ERP app has no HR screens
        return res("The HR login works only on the web and in Edox Flow. Use your normal login ID here.", code=403)
    hr = access.login_claims(user) if as_hr else {}

    #  info in token

    token = issue(user, {
        "username": user.login_username,
        "role": user.global_role.name if user.global_role else None,
        **hr,
    }, lasts=timedelta(hours=LOGIN_HOURS) if is_master_user(user) else None)

    from app.modules.consent.service import consent_status_for_login
    consent_required = consent_status_for_login(user.id)

    # date of birth and gender: the first screen after login already shows a birthday
    from app.modules.hr.employee import personal
    data = [{
        "token": token,
        **personal.as_json(personal.holder(user)),
        "id": user.id,
        "username": user.username,
        "role": user.global_role.name if user.global_role else None,
        "consent_required": consent_required,
        "hrLogin": {"payroll": hr["hrp"], "permissions": hr["permissions"]} if hr else None,
    }]

    return res("Succesfully Loggin", data)


def forgot_password(login_username: str):
    allowed, wait = runtime_store.hit_rate(f"rl:otp-send:{_digest(login_username)}", OTP_MAX_REQUESTS, LIMIT_WINDOW)
    if not allowed:
        return _too_many("Too many OTP requests.", wait)

    user = _hr_user(login_username) or User.query.filter_by(login_username=login_username).first()
    # a master ID's password is only changed on the server (scripts/master_id.py)
    if not user or is_master_user(user):
        return res("If this account exists, an OTP has been sent", [])

    otp = otp_store.generate_and_store(login_username)

    run_in_background(send_otp, user.wp_mobile, otp)

    return res("OTP sent to your registered WhatsApp number", [])


def verify_otp(login_username: str, otp: str):
    try:
        if not otp_store.verify_and_consume(login_username, otp):
            return res("Invalid or expired OTP", code=400)
    except otp_store.OtpCancelled:
        return res("Too many wrong tries, so this OTP is cancelled. Please request a new one.", code=429)

    reset_token = secrets.token_urlsafe(32)
    runtime_store.put(f"reset:{reset_token}", login_username, RESET_TOKEN_TTL)
    return res("OTP verified", [{"reset_token": reset_token}])


def reset_password(reset_token: str, new_password: str):
    login_username = runtime_store.pop(f"reset:{reset_token}") if reset_token else None
    if not login_username:
        return res("Invalid or expired reset token", code=400)

    hr_user = _hr_user(login_username)               # asked with the HR mail ID: only the HR password changes
    user = hr_user or User.query.filter_by(login_username=login_username).first()
    if not user or is_master_user(user):
        return res("User not found", code=404)

    try:
        if hr_user:
            from app.modules.hr.access import MIN_PASSWORD
            if len(new_password) < MIN_PASSWORD:
                return res(f"The HR password needs at least {MIN_PASSWORD} characters", code=400)
            user.set_hr_password(new_password)
        else:
            user.set_password(new_password)
        db.session.commit()
        runtime_store.release(f"rl:login-hr:{user.id}" if hr_user else _login_key(user.id))   # works at once
        return res("Password reset successfully", [])
    except Exception:
        db.session.rollback()
        return res("Failed to reset password", code=500)


# ── Profile picture ──────────────────────────────────────────────────────────

PROFILE_PIC_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}
PROFILE_PIC_MAX_BYTES = 5 * 1024 * 1024


def save_user_profile_picture(user, file):
    """Validate + upload `file` as `user`'s profile picture (does not commit).
    Returns (url, error_message). Used by /auth/profile-picture and the
    Settings → User create/update forms."""
    import time
    from app.cloudinary_uploader import upload_file_to_bunny, delete_file_from_storage

    if not file or not file.filename:
        return None, "No file provided"

    extension = file.filename.rsplit(".", 1)[-1].lower() if "." in file.filename else ""
    if extension not in PROFILE_PIC_EXTENSIONS:
        return None, "Profile photo: only JPG, PNG or WEBP images are allowed"

    file.stream.seek(0, 2)
    size = file.stream.tell()
    file.stream.seek(0)
    if size > PROFILE_PIC_MAX_BYTES:
        return None, "Profile photo must be 5 MB or smaller"

    # Same folder as the user's signature: users/<username>_<id>/
    url = upload_file_to_bunny(
        file=file,
        mainFolder="users",
        subFolder=f"{user.username}_{user.id}",
        fileName=f"profile_{int(time.time())}",
    )
    if not url:
        return None, "Profile photo upload failed"

    old_url = user.profile_picture
    user.profile_picture = url
    if old_url and old_url != url:
        delete_file_from_storage(old_url)
    return url, None


def upload_profile_picture(file):
    """Upload/replace the logged-in user's own profile picture."""
    from flask import g

    user = User.query.get(g.current_user["id"])
    if not user:
        return res("User not found", code=404)

    url, error = save_user_profile_picture(user, file)
    if error:
        return res(error, code=500 if error.endswith("failed") else 400)

    db.session.commit()
    return res("Profile picture updated", [{"id": user.id, "profilePicture": url}])


def get_me():
    """Basic info about the logged-in user (navbar avatar, birthday and event-day themes)."""
    from flask import g
    from app.modules.hr.employee import personal

    me = personal.own_row(g.current_user["id"])
    if not me:
        return res("User not found", code=404)
    return res("User fetched", [me])


def update_me(data):
    """The logged-in user changes their own date of birth and gender (My Profile)."""
    from flask import g
    from app.modules.hr.employee import personal

    user = User.query.get(g.current_user["id"])
    if not user:
        return res("User not found", code=404)
    if user.global_role and user.global_role.name == "guest":
        return res("Guest logins are shared, so personal details can't be saved", code=403)
    try:
        values = personal.clean(data)
    except personal.PersonalError as err:
        return res(str(err), code=400)
    if not values:
        return res("Nothing to change", code=400)
    record = personal.save(user, values)
    db.session.commit()
    return res("Your details are saved", [{"id": user.id, **personal.as_json(record)}])


def get_user_file(user_id, kind):
    """Stream a user's profile picture / signature through the API (https),
    so the browser never needs the raw media URL."""
    import os
    from flask import g, send_file
    from app.cloudinary_uploader import local_path_from_url

    if kind not in ("profile", "signature"):
        return res("Not found", code=404)

    # Signatures are sensitive: only the owner or a super admin
    # (role read from the DB — project tokens don't carry the role claim)
    if kind == "signature" and g.current_user["id"] != user_id:
        me = User.query.get(g.current_user["id"])
        if not me or not me.global_role or me.global_role.name != "super_admin":
            return res("Forbidden", code=403)

    user = User.query.get(user_id)
    if not user:
        return res("User not found", code=404)

    url = user.profile_picture if kind == "profile" else user.signature
    path = local_path_from_url(url)
    if not path or not os.path.isfile(path):
        return res("File not found", code=404)

    response = send_file(path, max_age=0)
    response.headers["Cache-Control"] = "private, no-cache"
    return response


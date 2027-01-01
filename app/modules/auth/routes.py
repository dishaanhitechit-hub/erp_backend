# app/modules/auth/routes.py

from flask import Blueprint, request
from .service import login_user, logout_user, forgot_password, verify_otp, reset_password, upload_profile_picture, get_me, update_me, get_user_file
from app.middleware.auth_middleware import login_required

auth_bp = Blueprint("auth", __name__)

@auth_bp.route("/login", methods=["POST"])
def login():
    data = request.get_json()

    loginUserName = data.get("loginUserName")
    password = data.get("password")

    # an HR mail ID opens HR, any other login ID the normal ERP
    # the web and Edox Flow have HR screens, the ERP app has none
    return login_user(loginUserName, password, hr_screens=data.get("web") is True or data.get("app") == "edox_flow")


@auth_bp.route("/logout", methods=["POST"])
@login_required
def logout():
    return logout_user()


@auth_bp.route("/forgot-password", methods=["POST"])
def forgot_password_route():
    data = request.get_json()
    return forgot_password(data.get("loginUserName", "").strip())


@auth_bp.route("/verify-otp", methods=["POST"])
def verify_otp_route():
    data = request.get_json()
    return verify_otp(
        data.get("loginUserName", "").strip(),
        data.get("otp", "").strip(),
    )


@auth_bp.route("/reset-password", methods=["POST"])
def reset_password_route():
    data = request.get_json()
    return reset_password(
        data.get("reset_token", "").strip(),
        data.get("new_password", ""),
    )


# Any logged-in user can upload their own profile picture.
# multipart/form-data with field "file" (jpg, jpeg, png, webp — max 5 MB).
@auth_bp.route("/profile-picture", methods=["POST"])
@login_required
def profile_picture_route():
    return upload_profile_picture(request.files.get("file"))


# Logged-in user's own basic info (name, role, profile picture URL).
@auth_bp.route("/me", methods=["GET"])
@login_required
def me_route():
    return get_me()


# Own date of birth and gender: {"dateOfBirth": "YYYY-MM-DD" | null, "gender": "Male" | "Female" | "Other" | null}
@auth_bp.route("/me", methods=["PUT"])
@login_required
def update_me_route():
    data = request.get_json(silent=True)
    return update_me(data if isinstance(data, dict) else {})


# Image of a user's profile picture or signature (kind = "profile" | "signature").
@auth_bp.route("/user-file/<int:user_id>/<kind>", methods=["GET"])
@login_required
def user_file_route(user_id, kind):
    return get_user_file(user_id, kind)


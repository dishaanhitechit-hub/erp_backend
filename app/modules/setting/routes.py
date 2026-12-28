# app/modules/setting/routes.py
import os
from flask import Blueprint, g, request ,jsonify
from app.middleware.auth_middleware import login_required
from app.response import res
from flask import send_from_directory
from app.middleware.role_middleware import require_super_admin, role_of
from .service import ( create_user,create_project,
                       create_approval_path,get_approval_paths,
                       get_all_users,get_all_project,get_edit_users,
                       get_user_by_id,
                       update_user,get_project_by_id,update_project,
                       delete_project_location,
                       create_project_location,update_project_location,get_project_locations,
                       employee_options,user_employee_sync,
                       )

from . import designation_service


setting_bp = Blueprint("setting", __name__)

UPLOAD_FOLDER = os.path.join(os.getcwd(), "uploads/signatures")

@setting_bp.route("/create-user", methods=["POST"])
@login_required
@require_super_admin
def create_user_route():
    result = create_user(request)

    if "error" in result:
        return res(result["error"], code=400)

    return result

@setting_bp.route("/employee-options", methods=["GET"])
@login_required
@require_super_admin
def employee_options_route():
    # employees with no login yet, for "pick from employee directory" on the user form
    return employee_options(request.args.get("search"))


@setting_bp.route("/user-employee-sync", methods=["GET", "POST"])
@login_required
@require_super_admin
def user_employee_sync_route():
    # GET = preview, POST = apply (same as scripts/sync_users_employees.py)
    return user_employee_sync(apply=request.method == "POST")


@setting_bp.route("/hr-access", methods=["GET"])
@login_required
@require_super_admin
def hr_access_route():
    from app.modules.hr import access
    return access.list_access()


@setting_bp.route("/hr-access/<int:userId>", methods=["PUT"])
@login_required
@require_super_admin
def hr_access_save_route(userId):
    from app.modules.hr import access
    return access.save_access(userId, request.get_json(silent=True) or {}, by=g.current_user["id"])


@setting_bp.route("/create-project", methods=["POST"])
@login_required
@require_super_admin
def create_project_route():
    data = request.get_json()

    if not data:
        return res("No data provided", code=400)

    result = create_project(data)

    if "error" in result:
        return res(result["error"], code=400)

    return res("Project created successfully", result)

# PROJECT ROLE =

# @setting_bp.route("/assign-role", methods=["POST"])
# @login_required
# @require_super_admin
# def assign_role_route():
#     data = request.get_json()
#
#     if not data:
#         return res("No data provided", code=400)
#
#     return assign_role(data)


# @setting_bp.route("/update-role/<int:role_id>", methods=["PUT"])
# @login_required
# def update_role_route(RoleId):
#     data = request.get_json()
#
#     result = update_role(
#         role_id=RoleId,
#         user_id=data.get("user_id"),
#         designation_id=data.get("DesignationId")
#     )
#
#     if "error" in result:
#         return res(result["error"], code=400)
#
#     return res("Role updated successfully", result)


# DESIGNATION — page rights only. Positions and people: /hr/org-structure

@setting_bp.route("/project-designations/<string:projectCode>", methods=["GET"])
@login_required
@require_super_admin
def project_designations_route(projectCode):
    # designations, people and rights counts of one project
    return designation_service.get_project_designations(projectCode)


@setting_bp.route("/designation-rights/<string:projectCode>/<int:teamId>/<int:designationId>",
                  methods=["GET", "PUT"])
@login_required
@require_super_admin
def designation_rights_route(projectCode, teamId, designationId):
    # PUT = {permissions: ["<page>.VIEW", ...], allProjects?} — the full list it should have
    if request.method == "PUT":
        return designation_service.set_rights(projectCode, teamId, designationId,
                                              request.get_json(silent=True) or {})
    return designation_service.get_rights(projectCode, teamId, designationId)


# @setting_bp.route("/designations", methods=["GET"])
# @login_required
# def get_designations_route():
#     return res("Designations fetched", get_all_designations())


#  USERS

@setting_bp.route("/users", methods=["GET"])
@login_required
def users():

    project_code = request.args.get(
        "projectCode"
    )

    data = get_all_users(
        project_code
    )

    return res(
        "Users fetched",
        data,
        200
    )


@setting_bp.route("/uploads/signatures/<filename>")
def get_signature(filename):
    return send_from_directory(UPLOAD_FOLDER, filename)

@setting_bp.route("/project-list", methods=["GET"])
@login_required
def get_project_list_route():
    exclude_current = request.args.get("excludeCurrent", "false").lower() == "true"
    current_project_code = request.args.get("currentProjectCode")
    return get_all_project(
        exclude_current=exclude_current,
        current_project_code=current_project_code
    )

@setting_bp.route("/user/<int:userId>", methods=["GET", "PUT"])
@login_required
@require_super_admin
def handle_user(userId):

    if request.method == "GET":
        return get_user_by_id(userId)

    if request.method == "PUT":
        # data = handle_user(request)
        return update_user(userId, request)

@setting_bp.route("/project/<int:projectId>", methods=["GET", "PUT"])
@login_required
def handle_project(projectId):
    # GET stays open to every login: order, GRN, SRN, GIN and sale bill forms read the project

    if request.method == "GET":
        return get_project_by_id(projectId)

    if request.method == "PUT":
        if role_of(g.current_user["id"]) != "super_admin":
            return res("Only super admin can change a project", [], 403)
        data = request.get_json()
        return update_project(projectId, data)


@setting_bp.route("/approval-path", methods=["POST"] )
@login_required
@require_super_admin
def create_approval():

    data = request.get_json()

    return create_approval_path(data)



@setting_bp.route(
    "/approval-path/list",
    methods=["GET"]
)
@login_required
@require_super_admin
def approval_path_list():

    project_code = request.args.get(
        "projectCode"
    )

    return get_approval_paths(
        project_code
    )

@setting_bp.route( "/edit-users", methods=["GET"])
@login_required
@require_super_admin
def edit_users_route():
    project_code = request.args.get(
        "projectCode"
    )
    return get_edit_users(
        project_code
    )


# ===========================
# CREATE LOCATION
# ===========================

@setting_bp.route(
    "/project-location",
    methods=["POST"]
)
@login_required
@require_super_admin
def create_project_location_route():

    return create_project_location(request)


# ===========================
# GET ALL LOCATIONS OF PROJECT
# ===========================

@setting_bp.route(
    "/project-location/<string:project_code>",
    methods=["GET"]
)
@login_required
def get_project_locations_route(

        project_code

):

    return get_project_locations(
        project_code
    )


# ===========================
# GET SINGLE LOCATION
# ===========================

# @setting_bp.route(
#     "/project-location/details/<int:location_id>",
#     methods=["GET"]
# )
# @login_required
# def get_project_location_route(
#
#         location_id
#
# ):
#
#     return get_project_location(
#         location_id
#     )


# ===========================
# UPDATE LOCATION
# ===========================

@setting_bp.route(
    "/project-location/<int:location_id>",
    methods=["PUT"]
)
@login_required
@require_super_admin
def update_project_location_route(

        location_id

):

    return update_project_location(
        request,
        location_id
    )


# ===========================
# DELETE LOCATION
# ===========================

@setting_bp.route(
    "/project-location/<int:location_id>",
    methods=["DELETE"]
)
@login_required
@require_super_admin
def delete_project_location_route(

        location_id

):

    return delete_project_location(
        location_id
    )
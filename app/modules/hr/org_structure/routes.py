"""HR > Organization Structure: the reporting hierarchy of a project's designations.

Designations, people and rights are set in Settings > Role & Designation (super admin);
this page only arranges who reports to whom.
"""
from flask import Blueprint, g, request

from app.middleware.auth_middleware import login_required
from app.models.project import Project
from app.modules.setting import designation_service
from app.modules.setting.permission_service import get_user_permissions
from app.response import res

org_structure_bp = Blueprint("org_structure", __name__)

PAGE = "org_structure"


def _access(project_code):
    """(can view, can edit) for this project, read from the saved rights — not from
    the token, which only covers the project the user last entered."""
    if g.current_user["role"] == "super_admin":
        return True, True
    project = Project.query.filter_by(project_code=project_code).first()
    if not project:
        return False, False
    perms = get_user_permissions(project.id, g.current_user["id"])
    edit = bool(perms.get(f"{PAGE}.EDIT"))
    return edit or bool(perms.get(f"{PAGE}.VIEW")), edit


@org_structure_bp.route("/<string:project_code>", methods=["GET", "PUT"])
@login_required
def org_structure_route(project_code):
    # PUT = {moves: [{id, parentId, sortOrder}]} — changed positions only
    can_view, can_edit = _access(project_code)
    if not (can_edit if request.method == "PUT" else can_view):
        return res("Access denied", code=403)
    if request.method == "PUT":
        return designation_service.move_nodes(project_code, request.get_json(silent=True) or {})
    return designation_service.get_tree(
        project_code, with_rights=False,
        extra={"canEdit": can_edit, "canManage": g.current_user["role"] == "super_admin"})

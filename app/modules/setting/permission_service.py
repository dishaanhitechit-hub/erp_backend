from app.models.project_role import ProjectUserRole
from app.models.project_designation_permission import ProjectDesignationPermission
from app.models.project_user_permission import ProjectUserPermission
from app.models.feature_page import FeaturePage
from app.models.permission_action import PermissionAction
from app.models.user import User
from app.models.project import Project
from app.extensions import db
from app.response import res
from app.models.approval_path import ApprovalPath


def get_user_permissions(
        project_id,
        user_id
):
    """{"<page_code>.<ACTION>": bool, "<module>.APPROVER": True} for one user
    in one project. Cached per project AND user for a short time
    (REDIS_TTL_PERMISSIONS) and invalidated per project after any committed
    change to roles, designation / user permissions, approval paths, pages,
    actions or the project (app/utils/cache_invalidation.py)."""
    from app.utils.cache_registry import cached_permissions
    return cached_permissions(
        project_id, user_id,
        lambda: _load_user_permissions(project_id, user_id),
    )


def _load_user_permissions(
        project_id,
        user_id
):

    permission_map={}

    roles=ProjectUserRole.query.filter_by(
        project_id=project_id,
        user_id=user_id
    ).all()

    role_ids=[r.id for r in roles]

    designation_permissions=(

        db.session.query(
            FeaturePage.page_code,
            PermissionAction.action_name,
            ProjectDesignationPermission.allowed
        )

        .join(
            ProjectDesignationPermission,
            ProjectDesignationPermission.page_id
            ==FeaturePage.id
        )

        .join(
            PermissionAction,
            PermissionAction.id==
            ProjectDesignationPermission.action_id
        )

        # designation AND section: "Guest" in SITE and "Guest" in HO share the
        # designation row but each has its own rights
        .join(
            ProjectUserRole,
            (ProjectUserRole.project_id
             ==ProjectDesignationPermission.project_id)
            & (ProjectUserRole.designation_id
               ==ProjectDesignationPermission.designation_id)
            & (ProjectUserRole.team_id
               ==ProjectDesignationPermission.team_id)
        )

        .filter(
            ProjectUserRole.project_id
            ==project_id,

            ProjectUserRole.user_id
            ==user_id
        )

        .all()
    )

    for p in designation_permissions:

        key=(
            f"{p.page_code}."
            f"{p.action_name}"
        )

        # print(
        #     "Designation:",
        #     key,
        #     p.allowed
        # )

        permission_map[key] = (
                permission_map.get(
                    key,
                    False
                ) or p.allowed
        )

    user_permissions=(

        db.session.query(
            FeaturePage.page_code,
            PermissionAction.action_name,
            ProjectUserPermission.allowed
        )

        .join(
            ProjectUserPermission,
            ProjectUserPermission.page_id
            ==FeaturePage.id
        )

        .join(
            PermissionAction,
            PermissionAction.id
            ==ProjectUserPermission.action_id
        )

        .filter(
            ProjectUserPermission
            .project_user_role_id
            .in_(role_ids)
        )

        .all()
    )

    for p in user_permissions:

        key=(
            f"{p.page_code}."
            f"{p.action_name}"
        )

        # print(
        #     "User:",
        #     key,
        #     p.allowed
        # )

        permission_map[key] = (
                permission_map.get(
                    key,
                    False
                ) or p.allowed
        )
    approval_permissions = (

            ApprovalPath.query.filter_by(
                project_code=(
                    Project.query.get(
                        project_id
                    ).project_code
                ),
                user_id=user_id,
                path_type="APPROVER"
            ).all()

        )

    for p in approval_permissions:
            key = (
                f"{p.module_code}."
                f"APPROVER"
            )

            permission_map[
                key
            ] = True
    return permission_map



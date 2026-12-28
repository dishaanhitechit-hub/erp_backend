from flask_jwt_extended import get_jwt

from app.models.project import Project
from app.models.user import User
from app.modules.hr.access import HR_ONLY, in_hr
from app.modules.master_access.session import carry_over
from app.modules.setting.permission_service import get_user_permissions
from app.response import res
from app.utils.login_token import issue


def enter_project(project_code, user_id):
    if in_hr():
        return res("You are logged in as HR. To work in a project, log out and log in as User.", [], 403)
    project = Project.query.filter_by(project_code=project_code).first()
    user = User.query.get(user_id)

    permissions = {
        key: value
        for key, value in get_user_permissions(project.id, user.id).items()
        # HRMS pages that only an HR login opens: the right alone gives nothing here
        if value is True and key.split(".")[0] not in HR_ONLY
    }
    token_permissions = {
        key: value
        for key, value in permissions.items()
        if not key.endswith(".APPROVER")
    }

    # same login ("sid"), so logging out ends this token too
    # and a Master ID inside this account stays in the same visit, with the same end
    visit_claims, visit_left = carry_over()
    token = issue(user, {"projectId": project.id, "permissions": token_permissions, **visit_claims},
                  sid=get_jwt().get("sid"), lasts=visit_left)

    return res("success", [{"token": token, "permissions": permissions}])

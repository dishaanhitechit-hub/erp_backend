"""Organization Structure — the designations of a project, their people, and the role tree.
HR works here; the page rights of each designation are set by super admin in Settings.

Access: org_structure.VIEW / EDIT in that project (Settings → Role & Designation). Super admin
only hands out that right and has no access here without holding it, like the other HR pages.
The tree decides who sees whose tasks, so the permission is read from the database for the
tree's own project, not from the login token of whichever project is open.
"""
import re
from collections import defaultdict

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.designation import Designation
from app.models.feature_page import FeaturePage
from app.models.orgStructure import OrgNode
from app.models.permission_action import PermissionAction
from app.models.project import Project
from app.models.project_designation_permission import ProjectDesignationPermission as DesigPerm
from app.models.project_role import ProjectUserRole
from app.models.og_team import Team
from app.models.user import User
from app.modules.hr.org.hierarchy import ancestors
from app.modules.hr.org.suggest import suggest
from app.modules.mis.common import MisError, api, member_project_ids, parse_int, uid
from app.modules.setting import designation_service
from app.modules.setting.permission_service import get_user_permissions
from app.response import res

PAGE = "org_structure"
PLACEMENTS = ("root", "child", "parent", "parallel")
SIDES = ("bottom", "left", "right")
MAX_GAP = 4
COLORS_KEY = "org.level_colors."                         # + project id, in app_setting
DEFAULT_COLORS = ["#F9B90B", "#F25C7E", "#4B44D1", "#0E9384", "#D9622B", "#64748B"]


# ─────────────────────────────── access ────────────────────────────────

def _can(user_id, project_id, action):
    """The page right itself (EDIT implies VIEW) — no super admin shortcut.
    A project where nobody holds EDIT yet (a new one) is open to those who hold it elsewhere,
    otherwise its first designation could never be made."""
    perms = get_user_permissions(project_id, user_id)
    if perms.get(f"{PAGE}.EDIT") or (action == "VIEW" and perms.get(f"{PAGE}.VIEW")):
        return True
    editors = _editors()
    return project_id not in editors and any(user_id in users for users in editors.values())


def _editors():
    """{project_id: {active users holding org_structure.EDIT there}}"""
    out = defaultdict(set)
    for pid, u in (
        db.session.query(ProjectUserRole.project_id, ProjectUserRole.user_id)
        .join(User, User.id == ProjectUserRole.user_id)
        .join(DesigPerm, (DesigPerm.project_id == ProjectUserRole.project_id)
              & (DesigPerm.designation_id == ProjectUserRole.designation_id)
              & (DesigPerm.team_id == ProjectUserRole.team_id))
        .join(FeaturePage, FeaturePage.id == DesigPerm.page_id)
        .join(PermissionAction, PermissionAction.id == DesigPerm.action_id)
        .filter(FeaturePage.page_code == PAGE, PermissionAction.action_name == "EDIT",
                DesigPerm.allowed.is_(True), User.is_active.isnot(False))
        .distinct()):
        out[pid].add(u)
    return out


def _project(code, user_id, action):
    p = Project.query.filter_by(project_code=code).first() if code else None
    if not p:
        raise MisError("Project not found", 404)
    return _allowed(p, user_id, action)


def _allowed(project, user_id, action):
    if not _can(user_id, project.id, action):
        raise MisError("You do not have permission to change this structure" if action == "EDIT"
                       else "You do not have access to this structure", 403)
    return project


def _node_for_edit(node_id, user_id):
    n = OrgNode.query.get(node_id)
    if not n:
        raise MisError("This position is no longer in the structure. Refresh the page.", 404)
    p = _allowed(Project.query.get(n.project_id), user_id, "EDIT")
    _lock(p.id)
    db.session.expire_all()                       # re-read the tree after waiting for the lock
    n = OrgNode.query.get(node_id)
    if not n:
        raise MisError("This position is no longer in the structure. Refresh the page.", 404)
    return p, n


def _lock(project_id):
    """One change at a time per project, so two edits together can never form a loop."""
    db.session.query(Project.id).filter(Project.id == project_id).with_for_update().one()


# ─────────────────────────────── read ──────────────────────────────────

def _roles(project_id):
    """{(designation_id, team_id): [user, …]} — every role of the project, filled or not."""
    out = defaultdict(list)
    q = (db.session.query(ProjectUserRole.designation_id, ProjectUserRole.team_id, User)
         .outerjoin(User, User.id == ProjectUserRole.user_id)
         .filter(ProjectUserRole.project_id == project_id, ProjectUserRole.designation_id.isnot(None)))
    for did, tid, u in q:
        users = out[(did, tid)]
        if u and all(x["id"] != u.id for x in users):
            users.append({"id": u.id, "name": u.username, "empCode": u.emp_code, "active": u.is_active is not False,
                          "photo": u.profile_picture})
    for users in out.values():
        users.sort(key=lambda x: (x["name"] or "").lower())
    return out


def _look(n=None):
    return {"dx": n.offset_x if n else 0, "dy": n.offset_y if n else 0,
            "levelGap": n.level_gap if n else 1, "childSide": n.child_side if n else None}


def _colors(project_id):
    """Colour per level, top first; levels past the end repeat the last one."""
    from app.models.issueTracker import AppSetting
    row = db.session.get(AppSetting, f"{COLORS_KEY}{project_id}")
    saved = (row.value if row else None) or []
    return saved + DEFAULT_COLORS[len(saved):]


def _tree(project, user_id):
    roles = _roles(project.id)
    nodes = (OrgNode.query.filter_by(project_id=project.id)
             .order_by(OrgNode.sort_order.asc(), OrgNode.id.asc()).all())
    keys = set(roles) | {n.role_key for n in nodes}
    dnames = dict(db.session.query(Designation.id, Designation.name)
                  .filter(Designation.id.in_({d for d, _ in keys} or {-1})))
    tnames = dict(db.session.query(Team.id, Team.team_type)
                  .filter(Team.id.in_({t for _, t in keys if t} or {-1})))

    def role(key):
        return {"designationId": key[0], "designation": dnames.get(key[0]) or "—",
                "teamId": key[1], "team": tnames.get(key[1]), "users": roles.get(key, [])}

    placed = {n.role_key for n in nodes}
    unplaced = sorted((role(k) for k in roles if k not in placed),
                      key=lambda r: ((r["team"] or "").lower(), r["designation"].lower()))
    can_edit = _can(user_id, project.id, "EDIT")
    return {
        "projectCode": project.project_code, "projectName": project.project_name,
        "canEdit": can_edit, "colors": _colors(project.id),
        # no tree yet: a suggested one, only for people who can save it
        "draft": [{**_look(), "inSettings": True, **n} for n in suggest(unplaced)] if can_edit and not nodes else [],
        # inSettings False: the designation was removed from Role & Designation after it was placed
        "nodes": [{"id": n.id, "parentId": n.parent_id, "inSettings": n.role_key in roles,
                   **_look(n), **role(n.role_key)}
                  for n in nodes],
        "unplaced": unplaced,
        "teams": [{"id": t.id, "name": t.team_type} for t in Team.query.order_by(Team.id)],
    }


@api
def list_projects(user_id):
    """Projects whose structure the user may open."""
    user_id = uid(user_id)
    q = Project.query.order_by(Project.project_code.asc())
    editors = _editors()
    if any(user_id in users for users in editors.values()):      # also projects nobody manages yet
        mine = member_project_ids(user_id)
        q = [p for p in q if p.id in mine or p.id not in editors]
    else:
        q = q.filter(Project.id.in_(member_project_ids(user_id) or {-1}))
    return res("ok", [{"code": p.project_code, "name": p.project_name} for p in q
                      if _can(user_id, p.id, "VIEW")])


@api
def get_tree(project_code, user_id):
    user_id = uid(user_id)
    return res("ok", _tree(_project(project_code, user_id, "VIEW"), user_id))


# ─────────────────────────────── change ────────────────────────────────

def _next_order(project_id, parent_id):
    return (db.session.query(func.max(OrgNode.sort_order))
            .filter(OrgNode.project_id == project_id,
                    OrgNode.parent_id.is_(None) if parent_id is None else OrgNode.parent_id == parent_id)
            .scalar() or 0) + 1


def _node_in(project_id, node_id, field):
    n = OrgNode.query.filter_by(id=parse_int(node_id, field, allow_none=False), project_id=project_id).first()
    if not n:
        raise MisError("The chosen position is not in this project's structure. Refresh the page.", 404)
    return n


@api
def add_node(data, user_id):
    """{ projectCode, designationId, teamId, placement: root|child|parent|parallel, refNodeId }
    parent = the new position goes between refNode and whoever it reported to.
    levelGap (child only): 2 = drawn as a grandchild."""
    user_id = uid(user_id)
    project = _project(data.get("projectCode"), user_id, "EDIT")
    _lock(project.id)
    placement = data.get("placement") or "root"
    if placement not in PLACEMENTS:
        raise MisError(f"placement must be one of {', '.join(PLACEMENTS)}")
    did = parse_int(data.get("designationId"), "designationId", allow_none=False)
    tid = parse_int(data.get("teamId"), "teamId")
    if (did, tid) not in _roles(project.id):
        raise MisError("This designation is not in the project any more. Refresh the page.")
    if OrgNode.query.filter_by(project_id=project.id, designation_id=did, team_id=tid).first():
        raise MisError("This designation is already in the structure", 409)

    ref = None if placement == "root" else _node_in(project.id, data.get("refNodeId"), "refNodeId")
    parent_id = None if ref is None else ref.id if placement == "child" else ref.parent_id
    gap = _gap(data.get("levelGap")) if placement == "child" else ref.level_gap if placement == "parallel" else 1
    node = OrgNode(project_id=project.id, designation_id=did, team_id=tid, parent_id=parent_id, updated_by=user_id,
                   level_gap=gap,
                   sort_order=ref.sort_order if placement == "parent" else _next_order(project.id, parent_id))
    db.session.add(node)
    try:
        db.session.flush()
    except IntegrityError:
        raise MisError("This designation is already in the structure", 409)
    if placement == "parent":
        ref.parent_id, ref.updated_by = node.id, user_id
        # the new card takes over the place, the branch stays where it was put
        node.offset_x, node.offset_y, ref.offset_x, ref.offset_y = ref.offset_x, ref.offset_y, 0, 0
        ref.level_gap = max(1, ref.level_gap - 1)          # fills one of the skipped levels, if any
    db.session.commit()
    return res("Position added", _tree(project, user_id), 201)


@api
def move_node(node_id, data, user_id):
    """{ parentId: <node id> | null } — the whole branch moves with it."""
    user_id = uid(user_id)
    if "parentId" not in data:
        raise MisError("parentId is required (null = top level)")
    project, node = _node_for_edit(node_id, user_id)
    parent_id = None
    if data["parentId"] is not None:
        parent_id = _node_in(project.id, data["parentId"], "parentId").id
        up = dict(db.session.query(OrgNode.id, OrgNode.parent_id).filter_by(project_id=project.id).all())
        if parent_id == node.id or node.id in ancestors(parent_id, up):
            raise MisError("A position cannot report to itself or to someone below it")
    if parent_id != node.parent_id:
        node.sort_order = _next_order(project.id, parent_id)
        node.parent_id, node.updated_by = parent_id, user_id
        node.offset_x = node.offset_y = 0                  # goes to its place under the new senior
        node.level_gap = 1
        db.session.commit()
    return res("Reporting line changed", _tree(project, user_id))


MAX_OFFSET = 20000


def _gap(v):
    return min(MAX_GAP, parse_int(v, "levelGap", minimum=1) or 1)


def _side(v):
    if v not in (None, "", *SIDES):
        raise MisError(f"childSide must be one of {', '.join(SIDES)}")
    return v or None


def _offset(v, field):
    return min(MAX_OFFSET, parse_int(v, field, minimum=-MAX_OFFSET, allow_none=False))


@api
def set_look(node_id, data, user_id):
    """{ levelGap?, childSide? } — how a card and the people below it are drawn. No access change."""
    user_id = uid(user_id)
    n = OrgNode.query.get(node_id)
    if not n:
        raise MisError("This position is no longer in the structure. Refresh the page.", 404)
    project = _allowed(Project.query.get(n.project_id), user_id, "EDIT")
    if "levelGap" in data:
        n.level_gap = _gap(data["levelGap"])
    if "childSide" in data:
        n.child_side = _side(data["childSide"])
    db.session.commit()
    return res("Saved", _tree(project, user_id))


def _save_colors(project_id, colors, user_id):
    from app.models.issueTracker import AppSetting
    if not isinstance(colors, list) or len(colors) > 20 or \
            any(not re.fullmatch(r"#[0-9a-fA-F]{6}", str(c)) for c in colors):
        raise MisError("Colours must be a list like #4B44D1")
    key = f"{COLORS_KEY}{project_id}"
    row = db.session.get(AppSetting, key)
    if row is None:
        row = AppSetting(key=key)
        db.session.add(row)
    row.value, row.updated_by = colors, user_id


@api
def set_colors(data, user_id):
    """{ projectCode, colors: ["#F9B90B", …] } — one per level, top first."""
    user_id = uid(user_id)
    project = _project(data.get("projectCode"), user_id, "EDIT")
    _save_colors(project.id, data.get("colors"), user_id)
    db.session.commit()
    return res("Colours saved", {"colors": _colors(project.id)})


@api
def save_draft(data, user_id):
    """{ projectCode, colors?, nodes: [{ id, parentId, designationId, teamId, dx, dy, levelGap, childSide }] }
    Saves the checked draft as the project's first tree. ids are the page's own, only to link the rows."""
    user_id = uid(user_id)
    project = _project(data.get("projectCode"), user_id, "EDIT")
    _lock(project.id)
    if OrgNode.query.filter_by(project_id=project.id).first():
        raise MisError("Someone has already saved a structure for this project. Refresh the page.", 409)
    rows = data.get("nodes") or []
    if not rows:
        raise MisError("The structure is empty")
    roles, made, up = _roles(project.id), {}, {}
    for i, r in enumerate(rows):
        key = (parse_int(r.get("designationId"), "designationId", allow_none=False), parse_int(r.get("teamId"), "teamId"))
        if key not in roles:
            raise MisError("A designation in this draft is no longer set for the project. Refresh the page.", 409)
        made[r.get("id")] = OrgNode(
            project_id=project.id, designation_id=key[0], team_id=key[1], sort_order=i, updated_by=user_id,
            offset_x=_offset(r.get("dx") or 0, "dx"), offset_y=_offset(r.get("dy") or 0, "dy"),
            level_gap=_gap(r.get("levelGap")), child_side=_side(r.get("childSide")))
        up[r.get("id")] = r.get("parentId")
    if len(made) != len(rows) or len({n.role_key for n in made.values()}) != len(rows):
        raise MisError("A designation is in the draft twice")
    for rid, pid in up.items():
        if pid is not None and (pid not in made or pid == rid or rid in ancestors(pid, up)):
            raise MisError("The reporting lines in this draft are not valid")
    db.session.add_all(made.values())
    db.session.flush()
    for rid, pid in up.items():
        made[rid].parent_id = made[pid].id if pid is not None else None
    if data.get("colors"):
        _save_colors(project.id, data["colors"], user_id)
    db.session.commit()
    return res("Structure saved", _tree(project, user_id), 201)


@api
def place_node(node_id, data, user_id):
    """{ dx, dy } — card dragged on the canvas. Changes no reporting line."""
    user_id = uid(user_id)
    n = OrgNode.query.get(node_id)
    if not n:
        raise MisError("This position is no longer in the structure. Refresh the page.", 404)
    _allowed(Project.query.get(n.project_id), user_id, "EDIT")
    n.offset_x, n.offset_y = _offset(data.get("dx"), "dx"), _offset(data.get("dy"), "dy")
    db.session.commit()
    return res("Saved", {"id": n.id, "dx": n.offset_x, "dy": n.offset_y})


@api
def auto_arrange(data, user_id):
    """{ projectCode } — every card back to its automatic place."""
    user_id = uid(user_id)
    project = _project(data.get("projectCode"), user_id, "EDIT")
    OrgNode.query.filter_by(project_id=project.id).update({"offset_x": 0, "offset_y": 0})
    db.session.commit()
    return res("Structure arranged", _tree(project, user_id))


@api
def remove_node(node_id, user_id):
    """Take a position out of the tree. Positions under it move up to its parent. The
    designation itself stays in the project, as not placed."""
    user_id = uid(user_id)
    project, node = _node_for_edit(node_id, user_id)
    for child in OrgNode.query.filter_by(parent_id=node.id).all():
        child.parent_id, child.updated_by = node.parent_id, user_id
        child.offset_x = child.offset_y = 0
    db.session.flush()
    db.session.delete(node)
    db.session.commit()
    return res("Position removed from the structure", _tree(project, user_id))


# ───────────────────────── designations and people ─────────────────────

@api
def list_people(project_code, user_id):
    """Active users, to pick who holds a designation."""
    _project(project_code, uid(user_id), "EDIT")
    return designation_service.user_options()


def _done(result, project_id, user_id):
    """The fresh tree after a successful change, else the error as it is."""
    body, code = result
    if code >= 400:
        return body, code
    project = db.session.get(Project, project_id)
    tree = _tree(project, user_id) if _can(user_id, project_id, "VIEW") else None
    return res(body["message"], tree, code)


def _designation_node(data, user_id):
    project = _project(data.get("projectCode"), user_id, "EDIT")
    node = designation_service.find_node(
        project.id, parse_int(data.get("teamId"), "teamId"),
        parse_int(data.get("designationId"), "designationId", allow_none=False))
    if not node:
        raise MisError("This designation no longer exists. Refresh the page.", 404)
    return project.id, node.id


@api
def add_designation(data, user_id):
    """{ projectCode, designationName, teamId, userId? } — it starts without page rights."""
    user_id = uid(user_id)
    project_id = _project(data.get("projectCode"), user_id, "EDIT").id
    return _done(designation_service.create_node({
        "designationName": data.get("designationName"), "teamId": data.get("teamId"),
        "userId": data.get("userId"), "projectId": project_id}), project_id, user_id)


@api
def update_designation(data, user_id):
    """{ projectCode, designationId, teamId, designationName?, userId? } — only what is sent."""
    user_id = uid(user_id)
    project_id, node_id = _designation_node(data, user_id)
    changes = {k: data[k] for k in ("designationName", "userId") if k in data}
    return _done(designation_service.update_node(node_id, changes), project_id, user_id)


@api
def delete_designation(data, user_id):
    """{ projectCode, designationId, teamId } — with its person, rights and place in the tree."""
    user_id = uid(user_id)
    project_id, node_id = _designation_node(data, user_id)
    return _done(designation_service.delete_node(node_id), project_id, user_id)

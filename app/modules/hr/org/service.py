"""Organization Structure — build the role tree of a project.

Access: org_structure.VIEW / EDIT in that project (Settings → Role & Designation); super admin
always. The tree decides who sees whose tasks, so the permission is read from the database for
the tree's own project, not from the login token of whichever project is open.
"""
from collections import defaultdict

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.designation import Designation
from app.models.orgStructure import OrgNode
from app.models.project import Project
from app.models.project_role import ProjectUserRole
from app.models.og_team import Team
from app.models.user import User
from app.modules.hr.org.hierarchy import ancestors
from app.modules.mis.common import MisError, api, has_perm, is_super, member_project_ids, parse_int, uid
from app.response import res

PAGE = "org_structure"
PLACEMENTS = ("root", "child", "parent", "parallel")


# ─────────────────────────────── access ────────────────────────────────

def _project(code, user_id, action):
    p = Project.query.filter_by(project_code=code).first() if code else None
    if not p:
        raise MisError("Project not found", 404)
    return _allowed(p, user_id, action)


def _allowed(project, user_id, action):
    if not has_perm(user_id, project.id, PAGE, action):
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
            users.append({"id": u.id, "name": u.username, "empCode": u.emp_code, "active": u.is_active is not False})
    for users in out.values():
        users.sort(key=lambda x: (x["name"] or "").lower())
    return out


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
    return {
        "projectCode": project.project_code, "projectName": project.project_name,
        "canEdit": has_perm(user_id, project.id, PAGE, "EDIT"),
        # inSettings False: the designation was removed from Role & Designation after it was placed
        "nodes": [{"id": n.id, "parentId": n.parent_id, "inSettings": n.role_key in roles,
                   "dx": n.offset_x, "dy": n.offset_y, **role(n.role_key)}
                  for n in nodes],
        "unplaced": unplaced,
    }


@api
def list_projects(user_id):
    """Projects whose structure the user may open."""
    user_id = uid(user_id)
    q = Project.query.order_by(Project.project_code.asc())
    if not is_super(user_id):
        q = q.filter(Project.id.in_(member_project_ids(user_id) or {-1}))
    return res("ok", [{"code": p.project_code, "name": p.project_name} for p in q
                      if has_perm(user_id, p.id, PAGE, "VIEW")])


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
    parent = the new position goes between refNode and whoever it reported to."""
    user_id = uid(user_id)
    project = _project(data.get("projectCode"), user_id, "EDIT")
    _lock(project.id)
    placement = data.get("placement") or "root"
    if placement not in PLACEMENTS:
        raise MisError(f"placement must be one of {', '.join(PLACEMENTS)}")
    did = parse_int(data.get("designationId"), "designationId", allow_none=False)
    tid = parse_int(data.get("teamId"), "teamId")
    if (did, tid) not in _roles(project.id):
        raise MisError("This designation is not set for the project. Add it in Settings → Role & Designation first.")
    if OrgNode.query.filter_by(project_id=project.id, designation_id=did, team_id=tid).first():
        raise MisError("This designation is already in the structure", 409)

    ref = None if placement == "root" else _node_in(project.id, data.get("refNodeId"), "refNodeId")
    parent_id = None if ref is None else ref.id if placement == "child" else ref.parent_id
    node = OrgNode(project_id=project.id, designation_id=did, team_id=tid, parent_id=parent_id, updated_by=user_id,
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
        db.session.commit()
    return res("Reporting line changed", _tree(project, user_id))


MAX_OFFSET = 20000


@api
def place_node(node_id, data, user_id):
    """{ dx, dy } — card dragged on the canvas. Changes no reporting line."""
    user_id = uid(user_id)
    n = OrgNode.query.get(node_id)
    if not n:
        raise MisError("This position is no longer in the structure. Refresh the page.", 404)
    _allowed(Project.query.get(n.project_id), user_id, "EDIT")
    dx, dy = (parse_int(data.get(k), k, minimum=-MAX_OFFSET, allow_none=False) for k in ("dx", "dy"))
    n.offset_x, n.offset_y = min(dx, MAX_OFFSET), min(dy, MAX_OFFSET)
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
    designation itself stays in Role & Designation."""
    user_id = uid(user_id)
    project, node = _node_for_edit(node_id, user_id)
    for child in OrgNode.query.filter_by(parent_id=node.id).all():
        child.parent_id, child.updated_by = node.parent_id, user_id
        child.offset_x = child.offset_y = 0
    db.session.flush()
    db.session.delete(node)
    db.session.commit()
    return res("Position removed from the structure", _tree(project, user_id))

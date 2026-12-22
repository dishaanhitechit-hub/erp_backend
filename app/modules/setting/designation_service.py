# app/modules/setting/designation_service.py
"""
Designations of one project: who holds them and their page rights
(Settings > Role & Designation), and the reporting hierarchy between them
(HR > Organization Structure).

A "node" is a project_teams row: one designation in the HO or SITE section of one
project. Its person lives in project_user_roles (what the permission check reads)
and is mirrored to project_teams.user_id (what the project list reads).

Rules
  * a name is used once per project + section (case and spacing ignored); the same
    name is fine in the other section and in other projects. The database enforces
    it too (uq_project_team_name), so two people adding at once cannot get past it.
  * the hierarchy is one chart per project; a SITE designation may report to an HO
    one. sort_order NULL = not placed in the chart yet.
  * the hierarchy is descriptive: it grants no rights.
"""

from collections import Counter

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.approval_path import ApprovalPath
from app.models.designation import Designation
from app.models.feature_page import FeaturePage
from app.models.og_team import Team
from app.models.permission_action import PermissionAction
from app.models.project import Project
from app.models.project_designation_permission import ProjectDesignationPermission as DesigPerm
from app.models.project_role import ProjectUserRole
from app.models.project_user_permission import ProjectUserPermission
from app.models.team import ProjectTeam, designation_key
from app.models.user import User
from app.response import res

MAX_NAME = 100
RIGHTS = ("VIEW", "EDIT")   # the two rights this page manages


class Invalid(Exception):
    def __init__(self, message, code=400):
        super().__init__(message)
        self.message, self.code = message, code


def _run(work):
    """Run one write as one transaction: all of it is saved, or none of it."""
    try:
        out = work()
        db.session.commit()
        return out
    except Invalid as e:
        db.session.rollback()
        return res(e.message, code=e.code)
    except IntegrityError as e:
        db.session.rollback()
        if "uq_project_team_name" in str(e.orig) or "name_key" in str(e.orig):
            return res("This designation already exists in this section", code=409)
        raise
    except Exception:
        db.session.rollback()
        raise


def _int(value, label):
    if isinstance(value, bool):
        raise Invalid(f"{label} is not valid")
    try:
        return int(value)
    except (TypeError, ValueError):
        raise Invalid(f"{label} is not valid")


def _lock_project(project_id):
    """Writes to one project's designations run one after another, so two moves
    at the same time cannot together make a loop."""
    project = Project.query.filter_by(id=project_id).with_for_update().first()
    if not project:
        raise Invalid("Project not found", 404)
    return project


def _node(node_id):
    node = db.session.get(ProjectTeam, node_id)
    if not node:
        raise Invalid("Designation not found in this project", 404)
    project = _lock_project(node.project_id)
    # read again now that we hold the lock: it may have just been changed or deleted
    node = ProjectTeam.query.filter_by(id=node_id).populate_existing().first()
    if not node:
        raise Invalid("Designation not found in this project", 404)
    return node, project


def _slot(model, node):
    """Rows of `model` that belong to this node."""
    return model.query.filter_by(
        project_id=node.project_id, designation_id=node.designation_id, team_id=node.team_id)


def _purge_slot(project_id, team_id, designation_id):
    """Remove people and rights of a designation in one section."""
    slot = dict(project_id=project_id, team_id=team_id, designation_id=designation_id)
    DesigPerm.query.filter_by(**slot).delete(synchronize_session=False)
    _drop_roles(ProjectUserRole.query.filter_by(**slot).all())
    db.session.flush()


def _free_name(project_id, team_id, key):
    """A name was just given up. If an older duplicate was waiting for it (its key
    is "<key>#dup<id>"), that one now owns the name."""
    waiting = (ProjectTeam.query
               .filter_by(project_id=project_id, team_id=team_id)
               .order_by(ProjectTeam.id).all())
    if any(n.name_key == key for n in waiting):
        return
    for n in waiting:
        if n.designation and designation_key(n.designation.name) == key:
            n.name_key = key
            return


def _shares_slot(node):
    """True when an older duplicate row points at the very same designation + section,
    i.e. the role and rights rows are not this node's alone."""
    return db.session.query(ProjectTeam.id).filter(
        ProjectTeam.project_id == node.project_id,
        ProjectTeam.designation_id == node.designation_id,
        ProjectTeam.team_id == node.team_id,
        ProjectTeam.id != node.id).first() is not None


# ── read ─────────────────────────────────────────────────────────────────

def get_tree(project_code, with_rights=True, extra=None):
    """The whole page in a fixed number of queries, whatever the project size.
    Rights are only counted here; the panel loads one designation's rights when opened."""
    project = Project.query.filter_by(project_code=project_code).first()
    if not project:
        return res("Project not found", code=404)

    nodes = (
        db.session.query(ProjectTeam, Designation.name)
        .outerjoin(Designation, Designation.id == ProjectTeam.designation_id)
        .filter(ProjectTeam.project_id == project.id)
        .order_by(ProjectTeam.sort_order, ProjectTeam.id)
        .all()
    )

    people = {}
    for desig_id, team_id, user_id, username, login, emp_code, active in (
        db.session.query(
            ProjectUserRole.designation_id, ProjectUserRole.team_id,
            User.id, User.username, User.login_username, User.emp_code, User.is_active)
        .join(User, User.id == ProjectUserRole.user_id)
        .filter(ProjectUserRole.project_id == project.id)
        .order_by(ProjectUserRole.id)
    ):
        people.setdefault((desig_id, team_id), []).append({
            "id": user_id, "name": username, "empCode": emp_code, "active": bool(active),
            **({"loginName": login} if with_rights else {})})

    counts = {} if not with_rights else {
        (d, t, action): n
        for d, t, action, n in (
            db.session.query(
                DesigPerm.designation_id, DesigPerm.team_id, PermissionAction.action_name,
                func.count(func.distinct(DesigPerm.page_id)))
            .join(PermissionAction, PermissionAction.id == DesigPerm.action_id)
            .filter(DesigPerm.project_id == project.id, DesigPerm.allowed.is_(True))
            .group_by(DesigPerm.designation_id, DesigPerm.team_id, PermissionAction.action_name))
    }

    used = Counter((n.team_id, designation_key(name)) for n, name in nodes)

    out = []
    for n, name in nodes:
        slot = (n.designation_id, n.team_id)
        holders = people.get(slot, [])
        out.append({
            "id": n.id,
            "name": name or "",
            "teamId": n.team_id,
            "parentId": n.parent_id,
            "sortOrder": n.sort_order,
            "user": holders[0] if holders else None,
            "otherUsers": holders[1:],     # only old data has more than one
            "duplicate": used[(n.team_id, designation_key(name))] > 1,
            **({"viewCount": counts.get((*slot, "VIEW"), 0),
                "editCount": counts.get((*slot, "EDIT"), 0)} if with_rights else {}),
        })

    return res("Designations fetched", {
        "projectId": project.id,
        "projectCode": project.project_code,
        "projectName": project.project_name,
        "clientName": project.client_name,
        "teams": [{"id": t.id, "name": t.team_type} for t in Team.query.order_by(Team.id)],
        "nodes": out,
        **(extra or {}),
    })


def user_options():
    """Active users for the person picker: names only, one query."""
    rows = (db.session.query(User.id, User.username, User.login_username, User.emp_code)
            .filter(User.is_active.is_(True)).order_by(User.username))
    return res("Users fetched", [
        {"id": i, "name": n, "loginName": l, "empCode": e} for i, n, l, e in rows])


def _granted(node):
    """{(page_code, action): permission row} for this node's VIEW / EDIT rights."""
    rows = (
        db.session.query(DesigPerm, FeaturePage.page_code, PermissionAction.action_name)
        .join(FeaturePage, FeaturePage.id == DesigPerm.page_id)
        .join(PermissionAction, PermissionAction.id == DesigPerm.action_id)
        .filter(DesigPerm.project_id == node.project_id,
                DesigPerm.designation_id == node.designation_id,
                DesigPerm.team_id == node.team_id,
                PermissionAction.action_name.in_(RIGHTS)))
    out = {}
    for row, page, action in rows:
        out.setdefault((page, action), []).append(row)
    return out


def get_permissions(node_id):
    node = db.session.get(ProjectTeam, node_id)
    if not node:
        return res("Designation not found in this project", code=404)
    return res("Permissions fetched", {
        "id": node.id,
        "granted": sorted(f"{p}.{a}" for (p, a), rows in _granted(node).items()
                          if any(r.allowed for r in rows)),
    })


# ── name ─────────────────────────────────────────────────────────────────

def _clean_name(raw):
    name = " ".join(str(raw or "").split())
    if not name:
        raise Invalid("Designation name is required")
    if len(name) > MAX_NAME:
        raise Invalid(f"Designation name can have at most {MAX_NAME} characters")
    return name


def _assert_free(project_id, team_id, name, except_id=None):
    q = (db.session.query(ProjectTeam.id, Designation.name)
         .join(Designation, Designation.id == ProjectTeam.designation_id)
         .filter(ProjectTeam.project_id == project_id, ProjectTeam.team_id == team_id))
    if except_id:
        q = q.filter(ProjectTeam.id != except_id)
    key = designation_key(name)
    for _, existing in q:
        if designation_key(existing) == key:
            team = db.session.get(Team, team_id)
            section = team.team_type if team else "this"
            raise Invalid(f'"{existing}" already exists in the {section} section of this project', 409)


def _designation(name):
    """The shared designations row with exactly this name (created when new)."""
    d = Designation.query.filter_by(name=name).first()
    if not d:
        try:
            with db.session.begin_nested():
                d = Designation(name=name)
                db.session.add(d)
        except IntegrityError:   # another project added the same name just now
            d = Designation.query.filter_by(name=name).one()
    return d


def _rename(node, name):
    """Other projects share the designations row, so this project's rows move to the
    row with the new name instead of the shared name being edited."""
    _assert_free(node.project_id, node.team_id, name, except_id=node.id)
    old_key = designation_key(node.designation.name) if node.designation else None
    target = _designation(name)
    if target.id != node.designation_id:
        _purge_slot(node.project_id, node.team_id, target.id)  # leftovers must not pass on rights
        if _shares_slot(node):
            # the twin keeps the person; this one keeps a copy of the rights
            for row in _slot(DesigPerm, node).all():
                db.session.add(DesigPerm(
                    project_id=row.project_id, designation_id=target.id, team_id=row.team_id,
                    page_id=row.page_id, action_id=row.action_id, allowed=row.allowed))
            db.session.add(ProjectUserRole(
                project_id=node.project_id, designation_id=target.id, team_id=node.team_id))
            node.user_id = None
        else:
            for model in (ProjectUserRole, DesigPerm):
                _slot(model, node).update(
                    {"designation_id": target.id}, synchronize_session=False)
        node.designation_id = target.id
    node.name_key = designation_key(name)
    db.session.flush()
    db.session.expire(node, ["designation"])
    if old_key and old_key != node.name_key:
        _free_name(node.project_id, node.team_id, old_key)


# ── create / update / delete ─────────────────────────────────────────────

def create_node(data):
    def work():
        name = _clean_name(data.get("designationName"))
        project = _lock_project(_int(data.get("projectId"), "Project"))
        team = db.session.get(Team, _int(data.get("teamId"), "Section"))
        if not team:
            raise Invalid("Section not found")
        _assert_free(project.id, team.id, name)

        designation = _designation(name)
        _purge_slot(project.id, team.id, designation.id)  # leftovers must not pass on rights
        node = ProjectTeam(project_id=project.id, team_id=team.id,
                           designation_id=designation.id, name_key=designation_key(name))
        db.session.add(node)
        db.session.add(ProjectUserRole(
            project_id=project.id, designation_id=designation.id, team_id=team.id))
        db.session.flush()
        # drawn straight into the hierarchy: place it (and shift its siblings) too
        if data.get("placement"):
            _apply_moves(project.id, data["placement"], new_id=node.id)
        return res("Designation added", [{
            "id": node.id, "designationId": node.designation_id, "designationName": name,
            "teamId": team.id, "teamName": team.team_type}], 201)
    return _run(work)


def update_node(node_id, data):
    """Change any of designationName, userId, permissions — only what is sent."""
    def work():
        node, project = _node(node_id)
        skipped = []
        if "designationName" in data:
            _rename(node, _clean_name(data["designationName"]))
        if "userId" in data:
            raw = data["userId"]
            _assign(node, None if raw in (None, "") else _int(raw, "User"))
        if "permissions" in data:
            skipped = _set_permissions(node, project, data["permissions"])
        return res("Designation saved", {"id": node.id, "skippedPages": skipped})
    return _run(work)


def _drop_roles(roles):
    ids = [r.id for r in roles]
    if ids:
        ProjectUserPermission.query.filter(
            ProjectUserPermission.project_user_role_id.in_(ids)).delete(synchronize_session=False)
        for r in roles:
            db.session.delete(r)


def _assign(node, user_id):
    if user_id is not None:
        user = db.session.get(User, user_id)
        if not user:
            raise Invalid("User not found", 404)
    roles = _slot(ProjectUserRole, node).order_by(ProjectUserRole.id).all()
    held = [r for r in roles if r.user_id is not None]
    current = held[0].user_id if held else None
    if current == user_id and len(held) <= 1:
        node.user_id = user_id
        return
    if user_id is not None and user_id != current and not user.is_active:
        raise Invalid("This user is inactive")

    # one designation = one person: keep one row, free of the last person's own overrides
    keep = held[0] if held else (roles[0] if roles else None)
    _drop_roles([r for r in roles if r is not keep])
    db.session.flush()
    if keep is None:
        keep = ProjectUserRole(project_id=node.project_id, designation_id=node.designation_id,
                               team_id=node.team_id)
        db.session.add(keep)
    elif current != user_id:
        ProjectUserPermission.query.filter_by(
            project_user_role_id=keep.id).delete(synchronize_session=False)
    keep.user_id = user_id
    node.user_id = user_id
    _slot(DesigPerm, node).update({"user_id": user_id}, synchronize_session=False)
    db.session.flush()


def _set_permissions(node, project, granted):
    """`granted` = every right the designation should have, as "<page>.VIEW" / "<page>.EDIT".
    Only the differences are written. Returns the pages that could not be saved
    because they have no feature_pages row yet."""
    if not isinstance(granted, list):
        raise Invalid("permissions must be a list")
    want = set()
    for key in granted:
        page, _, action = str(key).rpartition(".")
        if not page or action not in RIGHTS:
            raise Invalid(f"Unknown right: {key}")
        want.add((page, action))
        if action == "EDIT":
            want.add((page, "VIEW"))     # editing needs viewing

    have = _granted(node)
    allowed = {k for k, rows in have.items() if any(r.allowed for r in rows)}
    pages = {code: i for i, code in db.session.query(FeaturePage.id, FeaturePage.page_code)
             .filter(FeaturePage.page_code.in_({p for p, _ in want}))}
    actions = {name: i for i, name in db.session.query(PermissionAction.id, PermissionAction.action_name)
               .filter(PermissionAction.action_name.in_(RIGHTS))}

    for key, rows in have.items():
        if key not in want or key not in allowed:
            for r in rows:
                db.session.delete(r)
    db.session.flush()

    roles = _slot(ProjectUserRole, node).all()
    holders = {r.user_id for r in roles if r.user_id is not None}
    skipped = set()
    for page, action in sorted(want - allowed):
        if page not in pages or action not in actions:
            skipped.add(page)
            continue
        db.session.add(DesigPerm(
            project_id=node.project_id, designation_id=node.designation_id, team_id=node.team_id,
            page_id=pages[page], action_id=actions[action], allowed=True,
            user_id=next(iter(holders), None)))

    # personal overrides are not shown on the page; keeping them would leave
    # access that looks removed
    if roles:
        ProjectUserPermission.query.filter(
            ProjectUserPermission.project_user_role_id.in_([r.id for r in roles])
        ).delete(synchronize_session=False)
    db.session.flush()

    lost_edit = {p for p, a in allowed - want if a == "EDIT"}
    if lost_edit and holders:
        _drop_creators(project, holders, lost_edit)
    return sorted(skipped)


def _drop_creators(project, user_ids, pages):
    """Someone who can no longer edit a page is no longer a creator in its approval
    path — unless another designation of theirs in this project still allows it."""
    still = set(
        db.session.query(ProjectUserRole.user_id, FeaturePage.page_code)
        .join(DesigPerm, (DesigPerm.project_id == ProjectUserRole.project_id)
              & (DesigPerm.designation_id == ProjectUserRole.designation_id)
              & (DesigPerm.team_id == ProjectUserRole.team_id))
        .join(FeaturePage, FeaturePage.id == DesigPerm.page_id)
        .join(PermissionAction, PermissionAction.id == DesigPerm.action_id)
        .filter(ProjectUserRole.project_id == project.id, ProjectUserRole.user_id.in_(user_ids),
                PermissionAction.action_name == "EDIT", DesigPerm.allowed.is_(True),
                FeaturePage.page_code.in_(pages))
        .distinct())
    for row in ApprovalPath.query.filter(
            ApprovalPath.project_code == project.project_code,
            ApprovalPath.path_type == "CREATOR",
            ApprovalPath.user_id.in_(user_ids),
            ApprovalPath.module_code.in_(pages)):
        if (row.user_id, row.module_code) not in still:
            db.session.delete(row)


def delete_node(node_id):
    """Remove the designation with its person and rights. Whoever reported to it
    now reports to the designation above it."""
    def work():
        node, _ = _node(node_id)
        above = node.parent_id
        siblings = (ProjectTeam.query
                    .filter(ProjectTeam.project_id == node.project_id,
                            ProjectTeam.sort_order.isnot(None),
                            ProjectTeam.parent_id == above if above is not None
                            else ProjectTeam.parent_id.is_(None))
                    .order_by(ProjectTeam.sort_order, ProjectTeam.id).all())
        children = (ProjectTeam.query.filter_by(parent_id=node.id)
                    .order_by(ProjectTeam.sort_order, ProjectTeam.id).all())
        order = []
        for s in siblings:
            order.extend(children if s.id == node.id else [s])
        for i, n in enumerate(order):
            n.parent_id, n.sort_order = above, i
        db.session.flush()

        if not _shares_slot(node):
            _purge_slot(node.project_id, node.team_id, node.designation_id)
        project_id, team_id = node.project_id, node.team_id
        key = designation_key(node.designation.name) if node.designation else None
        db.session.delete(node)
        db.session.flush()
        if key:
            _free_name(project_id, team_id, key)
        return res("Designation removed from project")
    return _run(work)


def delete_node_by_slot(project_id, team_id, designation_id):
    node = ProjectTeam.query.filter_by(
        project_id=project_id, team_id=team_id, designation_id=designation_id).first()
    if not node:
        return res("Designation not found in this project", code=404)
    return delete_node(node.id)


# ── hierarchy ────────────────────────────────────────────────────────────

def move_nodes(project_code, data):
    def work():
        project = Project.query.filter_by(project_code=project_code).first()
        if not project:
            raise Invalid("Project not found", 404)
        _lock_project(project.id)
        moves = data.get("moves")
        if not isinstance(moves, list) or not moves:
            raise Invalid("moves is required")
        _apply_moves(project.id, moves)
        return res("Hierarchy saved")
    return _run(work)


def _apply_moves(project_id, moves, new_id=None):
    """moves: [{id, parentId, sortOrder}] — the changed designations only.
    sortOrder null takes it out of the chart. The finished chart is checked as a
    whole, so the order of the moves does not matter. In a create, id "new" is the
    designation being created."""
    if not isinstance(moves, list):
        raise Invalid("moves is required")
    nodes = {n.id: n for n in ProjectTeam.query
             .filter_by(project_id=project_id).populate_existing()}

    def ref(value):
        if value == "new" and new_id:
            return new_id
        node_id = _int(value, "Designation")
        if node_id not in nodes:
            raise Invalid("A designation in this change no longer exists. Reload the page.", 409)
        return node_id

    for m in moves:
        if not isinstance(m, dict):
            raise Invalid("moves is not valid")
        node = nodes[ref(m.get("id"))]
        order = m.get("sortOrder")
        parent = m.get("parentId")
        node.sort_order = None if order is None else _int(order, "Position")
        node.parent_id = None if parent is None or order is None else ref(parent)

    for n in nodes.values():
        seen, cur = {n.id}, n
        while cur.parent_id is not None:
            if cur.parent_id in seen:
                raise Invalid("A designation cannot report to itself or to someone below it")
            cur = nodes.get(cur.parent_id)
            if cur is None or cur.sort_order is None:
                raise Invalid("The designation above must be in the chart first. "
                              "Reload the page and try again.", 409)
            seen.add(cur.id)

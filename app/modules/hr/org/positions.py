"""The organization chart as data: numbering, and keeping project_user_roles in step.

project_user_roles stays the table every permission check, project list and task rule reads.
For a designation on the chart its rows are written here from org_assignments, never by hand."""
import json
from collections import namedtuple

from sqlalchemy import insert

from app.extensions import db
from app.models.designation import Designation
from app.models.feature_page import FeaturePage
from app.models.orgStructure import OrgAssignment, OrgNode, OrgPosition
from app.models.permission_action import PermissionAction
from app.models.project import Project
from app.models.project_designation_permission import ProjectDesignationPermission as DesigPerm
from app.models.project_role import ProjectUserRole
from app.models.project_user_permission import ProjectUserPermission
from app.modules.hr.org.hierarchy import ancestors


Entry = namedtuple("Entry", "p name number level rank scope department_id")


def numbered():
    """The chart from top to bottom, one query. For each entry:
      number         "1.1.3"
      level          how deep it is
      rank           what counts for "same level or below": everyone in a department ranks
                     with the department, a post ranks by its own level
      scope          organisation | company | project, inherited where not set
      department_id  the department it is in, or None"""
    rows = (db.session.query(OrgPosition, Designation.name)
            .outerjoin(Designation, Designation.id == OrgPosition.designation_id)
            .order_by(OrgPosition.sort_order, OrgPosition.id).all())
    ids = {p.id for p, _ in rows}
    kids = {}
    for p, title in rows:
        kids.setdefault(p.parent_id if p.parent_id in ids else None, []).append((p, p.name if p.is_department else title))
    out = []

    def walk(parent_id, prefix, level, department, scope):
        for i, (p, name) in enumerate(kids.get(parent_id, []), 1):
            inside = None if p.is_department else department
            here = (p.scope if inside is None else None) or scope
            e = Entry(p, name, f"{prefix}{i}", level, inside.level if inside else level, here, inside.p.id if inside else None)
            out.append(e)
            walk(p.id, f"{e.number}.", level + 1, e if p.is_department else department, here)
    walk(None, "", 1, None, "project")
    return out


def slots():
    """{(designation_id, team_id)} of the chart"""
    return {(d, t) for d, t in db.session.query(OrgPosition.designation_id, OrgPosition.team_id)
            .filter(OrgPosition.designation_id.isnot(None))}


def insert_all(model, rows):
    """All rows in one batch. A bulk statement, so the permission cache is refreshed as a whole
    after the commit (app/utils/cache_invalidation.py)."""
    if rows:
        db.session.execute(insert(model), rows)


def drop_roles(role_ids):
    role_ids = list(role_ids)
    if role_ids:
        ProjectUserPermission.query.filter(
            ProjectUserPermission.project_user_role_id.in_(role_ids)).delete(synchronize_session=False)
        ProjectUserRole.query.filter(ProjectUserRole.id.in_(role_ids)).delete(synchronize_session=False)


def sync_roles(position_ids=None, project_ids=None):
    """Make project_user_roles match org_assignments for these positions (default: all of
    them) in these projects (default: all). Only differences are written; the number of
    queries does not depend on how many people or projects there are."""
    db.session.flush()
    q = db.session.query(OrgPosition.id, OrgPosition.designation_id, OrgPosition.team_id).filter(
        OrgPosition.designation_id.isnot(None))
    if position_ids is not None:
        q = q.filter(OrgPosition.id.in_(list(position_ids)))
    slot_of = {i: (d, t) for i, d, t in q}
    if not slot_of:
        return
    projects = set(project_ids) if project_ids is not None else {i for (i,) in db.session.query(Project.id)}

    want = set()
    for pos, user, project in db.session.query(
            OrgAssignment.position_id, OrgAssignment.user_id, OrgAssignment.project_id
    ).filter(OrgAssignment.position_id.in_(list(slot_of))):
        for p in (projects if project is None else {project} & projects):
            want.add((p, user, *slot_of[pos]))

    wanted_slots = set(slot_of.values())
    have, extra = set(), []
    for r in db.session.query(
            ProjectUserRole.id, ProjectUserRole.project_id, ProjectUserRole.user_id,
            ProjectUserRole.designation_id, ProjectUserRole.team_id
    ).filter(ProjectUserRole.designation_id.in_({d for d, _ in wanted_slots}),
             ProjectUserRole.project_id.in_(projects)):
        if (r.designation_id, r.team_id) not in wanted_slots:
            continue
        key = (r.project_id, r.user_id, r.designation_id, r.team_id)
        if key in want and key not in have:
            have.add(key)
        else:
            extra.append(r.id)
    drop_roles(extra)
    insert_all(ProjectUserRole, [
        {"project_id": p, "user_id": u, "designation_id": d, "team_id": t} for p, u, d, t in sorted(want - have)])


def adopt(position, user_id=None):
    """People who already hold this designation in some project become holders of the position,
    so putting an existing designation on the chart takes nothing from anyone."""
    db.session.flush()
    held = {(u, p) for u, p in db.session.query(OrgAssignment.user_id, OrgAssignment.project_id)
            .filter_by(position_id=position.id)}
    for project_id, holder in db.session.query(ProjectUserRole.project_id, ProjectUserRole.user_id).filter(
            ProjectUserRole.designation_id == position.designation_id, ProjectUserRole.team_id == position.team_id,
            ProjectUserRole.user_id.isnot(None), ProjectUserRole.project_id.isnot(None)).distinct():
        if (holder, None) not in held and (holder, project_id) not in held:
            db.session.add(OrgAssignment(position_id=position.id, user_id=holder, project_id=project_id,
                                         created_by=user_id))
    db.session.flush()


def follow_in_old_trees(old_slot, new_slot, project_ids=None):
    """People of a designation got another one: their place in the older per-project trees goes
    along, so whoever is not on the chart yet stays above / below them (see hierarchy.py)."""
    if old_slot == new_slot:
        return
    db.session.flush()
    q = OrgNode.query.filter_by(designation_id=old_slot[0], team_id=old_slot[1])
    if project_ids is not None:
        q = q.filter(OrgNode.project_id.in_(list(project_ids)))
    for node in q.all():
        tree = OrgNode.query.filter_by(project_id=node.project_id).all()
        there = next((n for n in tree if (n.designation_id, n.team_id) == new_slot), None)
        if there is None:
            node.designation_id, node.team_id = new_slot
            continue
        # the new designation has its own place in this tree: the two become one
        parent = {n.id: n.parent_id for n in tree}
        node_is_below = there.id in ancestors(node.id, parent)
        branch = {there.id, *ancestors(there.id, parent)}
        for child in (n for n in tree if n.parent_id == node.id):
            child.parent_id = node.parent_id if node_is_below or child.id in branch else there.id
        db.session.flush()
        db.session.delete(node)
    db.session.flush()


def start_project(project_id):
    """A new project: everyone who works in all projects, and the rights set for all projects."""
    sync_roles(project_ids=[project_id])
    defaults = [(p, json.loads(p.default_rights)) for p in OrgPosition.query.filter(OrgPosition.default_rights.isnot(None))]
    if not defaults:
        return
    pages = dict(db.session.query(FeaturePage.page_code, FeaturePage.id).all())
    actions = dict(db.session.query(PermissionAction.action_name, PermissionAction.id).all())
    rows = []
    for p, rights in defaults:
        for right in rights:
            page, _, action = right.rpartition(".")
            if page in pages and action in actions:
                rows.append({"project_id": project_id, "designation_id": p.designation_id, "team_id": p.team_id,
                             "page_id": pages[page], "action_id": actions[action], "allowed": True})
    insert_all(DesigPerm, rows)

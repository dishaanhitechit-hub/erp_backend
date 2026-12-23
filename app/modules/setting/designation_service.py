# app/modules/setting/designation_service.py
"""
Settings > Role & Designation: page rights of each designation, per project (super admin).

The designations are those of the company's organization chart, listed by department. Who holds them and
how they are ordered is kept in HR > Organization Structure (app/modules/hr/org).
Designations made before the chart are listed too, until their people are moved onto it.

Rights belong to a "slot": project + designation + section (HO / SITE), the key every
permission check uses (permission_service.get_user_permissions).
"""
import json
from collections import defaultdict

from sqlalchemy import func

from app.extensions import db
from app.models.approval_path import ApprovalPath
from app.models.designation import Designation
from app.models.feature_page import FeaturePage
from app.models.og_team import Team
from app.models.orgStructure import OrgAssignment, OrgPosition
from app.models.permission_action import PermissionAction
from app.models.project import Project
from app.models.project_designation_permission import ProjectDesignationPermission as DesigPerm
from app.models.project_role import ProjectUserRole
from app.models.project_user_permission import ProjectUserPermission
from app.models.team import ProjectTeam
from app.models.user import User
from app.modules.hr.org import positions as chart
from app.response import res

RIGHTS = ("VIEW", "EDIT")   # the two rights this page manages


class Invalid(Exception):
    def __init__(self, message, code=400):
        super().__init__(message)
        self.message, self.code = message, code


# ── read ─────────────────────────────────────────────────────────────────

def get_project_designations(project_code):
    """The whole page in a fixed number of queries, whatever the size of the project.
    Rights are only counted here; the window loads one designation's rights when opened."""
    project = Project.query.filter_by(project_code=project_code).first()
    if not project:
        return res("Project not found", code=404)

    everywhere = {(p, u) for p, u in db.session.query(OrgAssignment.position_id, OrgAssignment.user_id)
                  .filter(OrgAssignment.project_id.is_(None))}
    people = defaultdict(list)
    for d, t, uid, name, code, active in (
            db.session.query(ProjectUserRole.designation_id, ProjectUserRole.team_id, User.id, User.username,
                             User.emp_code, User.is_active)
            .join(User, User.id == ProjectUserRole.user_id)
            .filter(ProjectUserRole.project_id == project.id).order_by(User.username)):
        people[(d, t)].append({"id": uid, "name": name, "empCode": code, "active": active is not False})

    counts = {(d, t, action): n for d, t, action, n in (
        db.session.query(DesigPerm.designation_id, DesigPerm.team_id, PermissionAction.action_name,
                         func.count(func.distinct(DesigPerm.page_id)))
        .join(PermissionAction, PermissionAction.id == DesigPerm.action_id)
        .filter(DesigPerm.project_id == project.id, DesigPerm.allowed.is_(True))
        .group_by(DesigPerm.designation_id, DesigPerm.team_id, PermissionAction.action_name))}

    def row(slot, name, **extra):
        return {"id": f"{slot[1]}:{slot[0]}", "designationId": slot[0], "teamId": slot[1], "name": name,
                "people": people.get(slot, []),
                "viewCount": counts.get((*slot, "VIEW"), 0), "editCount": counts.get((*slot, "EDIT"), 0), **extra}

    on_chart = set()
    nodes = []
    departments = []
    for e in chart.numbered():
        p = e.p
        if p.is_department:
            departments.append({"id": p.id, "name": e.name, "number": e.number, "teamId": p.team_id})
            continue
        on_chart.add(p.slot)
        r = row(p.slot, e.name, number=e.number, level=e.level, departmentId=e.department_id, onChart=True)
        for person in r["people"]:
            person["all"] = (p.id, person["id"]) in everywhere
        nodes.append(r)

    old = {(d, t) for d, t in db.session.query(ProjectTeam.designation_id, ProjectTeam.team_id)
           .filter(ProjectTeam.project_id == project.id)} | set(people)
    old = {s for s in old if None not in s} - on_chart
    names = dict(db.session.query(Designation.id, Designation.name)
                 .filter(Designation.id.in_({d for d, _ in old} or {-1})))
    nodes += [row(s, names.get(s[0], ""), number=None, level=None, departmentId=None, onChart=False)
              for s in sorted(old, key=lambda s: (s[1], (names.get(s[0]) or "").lower()))]

    return res("Designations fetched", {
        "projectId": project.id,
        "projectCode": project.project_code,
        "projectName": project.project_name,
        "clientName": project.client_name,
        "teams": [{"id": t.id, "name": t.team_type} for t in Team.query.order_by(Team.id)],
        "departments": departments,
        "nodes": nodes,
    })


def _slot(model, designation_id, team_id, project_ids):
    return model.query.filter(model.designation_id == designation_id, model.team_id == team_id,
                              model.project_id.in_(list(project_ids) or [-1]))


def _find(project_code, team_id, designation_id):
    """(project, chart position or None); 404 when this project has no such designation."""
    project = Project.query.filter_by(project_code=project_code).first()
    if not project:
        raise Invalid("Project not found", 404)
    position = OrgPosition.query.filter_by(designation_id=designation_id, team_id=team_id).first()
    if position is None and not any(
            _slot(m, designation_id, team_id, [project.id]).first() for m in (ProjectTeam, ProjectUserRole)):
        raise Invalid("Designation not found in this project", 404)
    return project, position


def get_rights(project_code, team_id, designation_id):
    try:
        project, _ = _find(project_code, team_id, designation_id)
    except Invalid as e:
        return res(e.message, code=e.code)
    rows = (db.session.query(FeaturePage.page_code, PermissionAction.action_name)
            .select_from(DesigPerm)
            .join(FeaturePage, FeaturePage.id == DesigPerm.page_id)
            .join(PermissionAction, PermissionAction.id == DesigPerm.action_id)
            .filter(DesigPerm.project_id == project.id, DesigPerm.designation_id == designation_id,
                    DesigPerm.team_id == team_id, DesigPerm.allowed.is_(True),
                    PermissionAction.action_name.in_(RIGHTS)).distinct())
    return res("Permissions fetched", {"granted": sorted(f"{p}.{a}" for p, a in rows)})


# ── write ────────────────────────────────────────────────────────────────

def set_rights(project_code, team_id, designation_id, data):
    """{permissions: ["<page>.VIEW", …], allProjects?} — everything this designation should have.
    allProjects: the same in every project, and in projects created later."""
    try:
        project, position = _find(project_code, team_id, designation_id)
        want = _wanted(data.get("permissions"))
        project_ids = [project.id]
        if data.get("allProjects"):
            if position is None:
                raise Invalid("Only designations on the organization chart can have the same rights in all projects")
            project_ids = [i for (i,) in db.session.query(Project.id)]
        # one change at a time for this designation
        Designation.query.filter_by(id=designation_id).with_for_update().one()
        skipped = _write(project_ids, designation_id, team_id, want)
        if data.get("allProjects"):
            position.default_rights = json.dumps(sorted(f"{p}.{a}" for p, a in want if p not in skipped))
        db.session.commit()
        return res("Rights saved", {"skippedPages": skipped, "projects": len(project_ids)})
    except Invalid as e:
        db.session.rollback()
        return res(e.message, code=e.code)
    except Exception:
        db.session.rollback()
        raise


def _wanted(granted):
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
    return want


def _write(project_ids, designation_id, team_id, want):
    """Only the differences are written, for all projects together. Returns the pages that
    could not be saved because they have no feature_pages row yet."""
    pages = dict(db.session.query(FeaturePage.page_code, FeaturePage.id)
                 .filter(FeaturePage.page_code.in_({p for p, _ in want} or {""})))
    actions = dict(db.session.query(PermissionAction.action_name, PermissionAction.id)
                   .filter(PermissionAction.action_name.in_(RIGHTS)))
    skipped = sorted({p for p, a in want if p not in pages or a not in actions})
    want = {(p, a) for p, a in want if p not in skipped}

    have, gone, lost_edit = set(), [], defaultdict(set)
    for rid, pid, page, action, allowed in (
            db.session.query(DesigPerm.id, DesigPerm.project_id, FeaturePage.page_code,
                             PermissionAction.action_name, DesigPerm.allowed)
            .join(FeaturePage, FeaturePage.id == DesigPerm.page_id)
            .join(PermissionAction, PermissionAction.id == DesigPerm.action_id)
            .filter(DesigPerm.project_id.in_(project_ids), DesigPerm.designation_id == designation_id,
                    DesigPerm.team_id == team_id, PermissionAction.action_name.in_(RIGHTS))):
        key = (pid, page, action)
        if allowed and (page, action) in want and key not in have:
            have.add(key)
            continue
        gone.append(rid)
        if allowed and action == "EDIT" and (page, action) not in want:
            lost_edit[pid].add(page)
    if gone:
        DesigPerm.query.filter(DesigPerm.id.in_(gone)).delete(synchronize_session=False)
    chart.insert_all(DesigPerm, [
        {"project_id": pid, "designation_id": designation_id, "team_id": team_id,
         "page_id": pages[page], "action_id": actions[action], "allowed": True}
        for pid in project_ids for page, action in sorted(want) if (pid, page, action) not in have])
    db.session.flush()

    # personal overrides are not shown on the page; keeping them would leave access
    # that looks removed
    roles = _slot(ProjectUserRole, designation_id, team_id, project_ids).with_entities(
        ProjectUserRole.id, ProjectUserRole.project_id, ProjectUserRole.user_id).all()
    if roles:
        ProjectUserPermission.query.filter(ProjectUserPermission.project_user_role_id.in_([r.id for r in roles])
                                           ).delete(synchronize_session=False)
    lost = {(r.project_id, r.user_id, page) for r in roles if r.user_id is not None
            for page in lost_edit.get(r.project_id, ())}
    if lost:
        _drop_creators(lost)
    return skipped


def _drop_creators(lost):
    """lost = {(project, user, page)}. Someone who can no longer edit a page is no longer a creator
    in its approval path — unless another designation of theirs there still allows it."""
    project_ids, users, pages = ({x[i] for x in lost} for i in range(3))
    still = set(
        db.session.query(ProjectUserRole.project_id, ProjectUserRole.user_id, FeaturePage.page_code)
        .join(DesigPerm, (DesigPerm.project_id == ProjectUserRole.project_id)
              & (DesigPerm.designation_id == ProjectUserRole.designation_id)
              & (DesigPerm.team_id == ProjectUserRole.team_id))
        .join(FeaturePage, FeaturePage.id == DesigPerm.page_id)
        .join(PermissionAction, PermissionAction.id == DesigPerm.action_id)
        .filter(ProjectUserRole.project_id.in_(project_ids), ProjectUserRole.user_id.in_(users),
                PermissionAction.action_name == "EDIT", DesigPerm.allowed.is_(True),
                FeaturePage.page_code.in_(pages)).distinct())
    code_to_id = {c: i for i, c in db.session.query(Project.id, Project.project_code)
                  .filter(Project.id.in_(project_ids))}
    for row in ApprovalPath.query.filter(
            ApprovalPath.project_code.in_(code_to_id), ApprovalPath.path_type == "CREATOR",
            ApprovalPath.user_id.in_(users), ApprovalPath.module_code.in_(pages)):
        key = (code_to_id[row.project_code], row.user_id, row.module_code)
        if key in lost and key not in still:
            db.session.delete(row)

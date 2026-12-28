"""Organization Structure — the company's chart, its designations and who holds them.

Who may do what
  * Admin 2 login (IT & System Control): everything — departments, posts, their order,
    designations and people.
  * HR: holds org_structure.EDIT (Settings → Role & Designation) through a designation inside a
    department of the type "hr". The same right on any other designation only lets it look.
    Works at the level of its own department and below it:
      - creates designations inside departments,
      - adds and removes people, in the projects where it holds that right,
      - renames, moves and deletes designations only when it works in all projects itself,
        because the chart is the same for all of them.
    Never departments, posts or the MD / CEO.
  * org_structure.VIEW (or EDIT outside HR): sees the chart with the people of those projects.
  * An HR login (app/modules/hr/access.py) sees the whole chart; its editing rights are the ones above.
  * Super admin only sets page rights, in Settings, and has no access here.

Rights are read from the database, not from the token of whichever project is open.
"""
from collections import defaultdict

from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.designation import Designation
from app.models.feature_page import FeaturePage
from app.models.og_team import Team
from app.models.orgStructure import OrgAssignment, OrgPosition
from app.models.permission_action import PermissionAction
from app.models.project import Project
from app.models.project_designation_permission import ProjectDesignationPermission as DesigPerm
from app.models.project_role import ProjectUserRole
from app.models.role import Role
from app.models.team import ProjectTeam, designation_key
from app.models.user import User
from app.modules.hr.access import in_hr
from app.modules.hr.org import positions as chart
from app.modules.mis.common import MisError, api, parse_int, uid
from app.response import res

PAGE = "org_structure"
MANAGER_ROLE = "admin2"
HR_TYPE = "hr"              # OrgPosition.icon of the HR & Administration departments
MAX_NAME = 100
SCOPES = ("organisation", "company", "project")
ICONS = ("director", "planning", "finance", "purchase", "plant", "hr", "engineering", "safety", "it",
         "business", "coordinator", "site", "execution", "supervision", "quality", "general")


# ─────────────────────────────── access ────────────────────────────────

class Access:
    """What one user may do here, worked out once per request."""

    def __init__(self, user_id):
        self.user_id = user_id
        self.manage = db.session.query(User.id).join(Role, Role.id == User.global_role_id).filter(
            User.id == user_id, Role.name == MANAGER_ROLE).first() is not None
        self.entries = chart.numbered()
        self.by_id = {e.p.id: e for e in self.entries}
        # ranks: {project_id: own rank there}; all_rank: own rank when working in every project
        self.view, self.ranks, self.all_rank = set(), {}, None
        if not self.manage:
            self._read_rights()
            if in_hr():                                              # an HR login looks at the whole company
                self.view |= {i for (i,) in db.session.query(Project.id)}

    def _read_rights(self):
        entry_of = {e.p.slot: e for e in self.entries if not e.p.is_department}
        edit_in = defaultdict(set)                                   # entry id → projects
        for pid, did, tid, action in (
                db.session.query(ProjectUserRole.project_id, ProjectUserRole.designation_id,
                                 ProjectUserRole.team_id, PermissionAction.action_name)
                .join(DesigPerm, (DesigPerm.project_id == ProjectUserRole.project_id)
                      & (DesigPerm.designation_id == ProjectUserRole.designation_id)
                      & (DesigPerm.team_id == ProjectUserRole.team_id))
                .join(FeaturePage, FeaturePage.id == DesigPerm.page_id)
                .join(PermissionAction, PermissionAction.id == DesigPerm.action_id)
                .filter(ProjectUserRole.user_id == self.user_id, FeaturePage.page_code == PAGE,
                        PermissionAction.action_name.in_(("VIEW", "EDIT")), DesigPerm.allowed.is_(True))):
            self.view.add(pid)
            e = entry_of.get((did, tid))
            if action == "EDIT" and e and e.department_id and self.by_id[e.department_id].p.icon == HR_TYPE:
                self.ranks[pid] = min(e.rank, self.ranks.get(pid, e.rank))
                edit_in[e.p.id].add(pid)
        if not self.ranks:
            return
        everywhere = {i for (i,) in db.session.query(Project.id)}
        for (pos,) in db.session.query(OrgAssignment.position_id).filter_by(user_id=self.user_id, project_id=None):
            if edit_in[pos] >= everywhere:
                rank = self.by_id[pos].rank
                self.all_rank = min(rank, self.all_rank or rank)

    def can_assign(self, e, project_id):
        """Put people on this designation in this project (None = in every project)?"""
        if self.manage:
            return True
        own = self.all_rank if project_id is None else self.ranks.get(project_id)
        return own is not None and e.rank >= own and e.scope != "organisation"

    def can_create_in(self, department):
        return self.manage or (bool(self.ranks) and department.rank >= min(self.ranks.values()))

    def can_shape(self, e):
        """Rename, move, delete this designation — it changes for every project."""
        return self.manage or (e.department_id is not None and self.all_rank is not None and e.rank >= self.all_rank)


def _access(user_id):
    a = Access(uid(user_id))
    if not a.manage and not a.view:
        raise MisError("You do not have access to the organization structure", 403)
    return a


def _manager_only(a):
    if not a.manage:
        raise MisError("Only the Admin 2 login (IT & System Control) can change departments and posts", 403)


# ─────────────────────────────── read ──────────────────────────────────

def _chart(a):
    projects = Project.query.with_entities(Project.id, Project.project_code, Project.project_name)
    if not a.manage:
        projects = projects.filter(Project.id.in_(a.view))
    projects = projects.order_by(Project.project_code).all()

    held = db.session.query(OrgAssignment.position_id, OrgAssignment.project_id, User.id, User.username,
                            User.emp_code, User.is_active, User.profile_picture).join(User, User.id == OrgAssignment.user_id)
    if not a.manage:
        held = held.filter(OrgAssignment.project_id.is_(None) | OrgAssignment.project_id.in_(a.view))
    people = defaultdict(dict)
    for pos, pid, u, name, code, active, photo in held.order_by(User.username, User.id):
        person = people[pos].setdefault(u, {"userId": u, "name": name, "empCode": code,
                                            "active": active is not False, "photo": photo, "all": False, "projectIds": []})
        if pid is None:
            person["all"] = True
        else:
            person["projectIds"].append(pid)

    return {
        "access": {
            "manage": a.manage, "allRank": a.all_rank,
            "projectRanks": {str(k): v for k, v in a.ranks.items()},
        },
        "teams": [{"id": t.id, "name": t.team_type} for t in Team.query.order_by(Team.id)],
        "projects": [{"id": i, "code": c, "name": n} for i, c, n in projects],
        "positions": [{
            "id": e.p.id, "kind": e.p.kind, "title": e.name, "number": e.number, "level": e.level, "rank": e.rank,
            "scope": e.scope, "parentId": e.p.parent_id, "departmentId": e.department_id, "teamId": e.p.team_id,
            "icon": e.p.icon, "people": list(people[e.p.id].values()),
        } for e in a.entries],
    }


@api
def get_chart(user_id):
    return res("ok", _chart(_access(user_id)))


@api
def list_people(user_id):
    """Active users, to pick who holds a position."""
    a = _access(user_id)
    if not a.manage and not a.ranks:
        raise MisError("You cannot assign people", 403)
    rows = (db.session.query(User.id, User.username, User.emp_code, User.login_username)
            .filter(User.is_active.isnot(False)).order_by(User.username))
    return res("ok", [{"id": i, "name": n, "empCode": e, "loginName": l} for i, n, e, l in rows])


def _saved(message, user_id, code=200):
    """Commit, then the whole fresh chart — the page never has to ask again."""
    try:
        db.session.commit()
    except IntegrityError:
        raise MisError("Someone else changed this at the same moment. Reload the page and try again.", 409)
    return res(message, _chart(Access(uid(user_id))), code)


# ─────────────────────────────── people ────────────────────────────────

def _entry(a, position_id):
    e = a.by_id.get(parse_int(position_id, "Position", allow_none=False))
    if not e:
        raise MisError("This is no longer on the chart. Reload the page.", 404)
    return e


NOT_YOURS = "You can assign people only in your own projects, at your department's level or below"


@api
def set_assignment(data, user_id):
    """{ positionId, userId, all?: bool, projectIds?: [] } — where this person holds this
    designation from now on. Nothing chosen = the person leaves it. Projects outside the
    user's reach are never touched."""
    a = _access(user_id)
    e = _entry(a, data.get("positionId"))
    if e.p.is_department:
        raise MisError("Choose a designation inside this department")
    OrgPosition.query.filter_by(id=e.p.id).with_for_update().one()
    person = db.session.get(User, parse_int(data.get("userId"), "Person", allow_none=False))
    if not person:
        raise MisError("Person not found", 404)
    raw = data.get("projectIds") or []
    if not isinstance(raw, list):
        raise MisError("projectIds must be a list")
    want_all = bool(data.get("all"))
    want = set() if want_all else {parse_int(x, "Project", allow_none=False) for x in raw}
    if e.scope == "organisation" and want:
        raise MisError(f"{e.name} is for the whole organisation, not for single projects")
    if e.scope == "project" and want_all:
        raise MisError(f"{e.name} is assigned per project. Choose the projects.")

    rows = OrgAssignment.query.filter_by(position_id=e.p.id, user_id=person.id).all()
    now_all = any(x.project_id is None for x in rows)
    now = {x.project_id for x in rows if x.project_id is not None}

    if want_all != now_all and not a.can_assign(e, None):
        raise MisError(NOT_YOURS, 403)
    if not want_all:
        outside = {x for x in now if not a.can_assign(e, x)}          # not mine to touch: they stay
        if any(not a.can_assign(e, x) for x in want - now):
            raise MisError(NOT_YOURS, 403)
        if not a.manage and not now_all and not any(a.can_assign(e, x) for x in now | want):
            raise MisError(NOT_YOURS, 403)
        want |= outside
        known = {i for (i,) in db.session.query(Project.id).filter(Project.id.in_(want or {-1}))}
        if want - known:
            raise MisError("A chosen project no longer exists. Reload the page.", 404)
    if ((want_all and not now_all) or want - now) and person.is_active is False:
        raise MisError("This person's login is inactive")

    if e.scope == "organisation" and want_all:                        # one person for the organisation
        OrgAssignment.query.filter(OrgAssignment.position_id == e.p.id, OrgAssignment.user_id != person.id
                                   ).delete(synchronize_session=False)
    for x in rows:
        if (x.project_id is None) != want_all or (x.project_id is not None and x.project_id not in want):
            db.session.delete(x)
    if want_all and not now_all:
        db.session.add(OrgAssignment(position_id=e.p.id, user_id=person.id, created_by=a.user_id))
    for x in want - now:
        db.session.add(OrgAssignment(position_id=e.p.id, user_id=person.id, project_id=x, created_by=a.user_id))
    chart.sync_roles([e.p.id])
    return _saved(f"{person.username} assigned" if want_all or want else f"{person.username} removed", user_id)


# ───────────────────── departments, posts, designations ────────────────

def _lock():
    """One change to the chart at a time, so two moves together can never form a loop."""
    db.session.query(OrgPosition.id).with_for_update().all()


def _clean_title(raw):
    title = " ".join(str(raw or "").split())
    if not title:
        raise MisError("Name is required")
    if len(title) > MAX_NAME:
        raise MisError(f"A name can have at most {MAX_NAME} characters")
    return title


def _team(raw):
    t = db.session.get(Team, parse_int(raw, "Section", allow_none=False))
    if not t:
        raise MisError("Choose HO or SITE")
    return t


def _assert_free(a, kind, title, team, except_id=None):
    """A name is used once per section: once among the designations, once among the departments."""
    key = designation_key(title)
    for e in a.entries:
        if e.p.id != except_id and e.p.kind == kind and e.p.team_id == team.id and designation_key(e.name) == key:
            where = a.by_id[e.department_id].name if e.department_id else "the chart"
            raise MisError(f"“{e.name}” already exists in {team.team_type}, in {where}. Use a fuller name."
                           if kind == "designation" else f"{team.team_type} already has a department “{e.name}”", 409)


def _designation(title):
    d = Designation.query.filter_by(name=title).first()
    if not d:
        d = Designation(name=title)
        db.session.add(d)
        db.session.flush()
    return d


def _put(position, parent_id, index):
    """Place among the new siblings (index None = last) and renumber them."""
    siblings = [s for s in OrgPosition.query.filter(
        OrgPosition.parent_id.is_(None) if parent_id is None else OrgPosition.parent_id == parent_id)
        .order_by(OrgPosition.sort_order, OrgPosition.id) if s.id != position.id]
    index = len(siblings) if index is None else max(0, min(index, len(siblings)))
    siblings.insert(index, position)
    position.parent_id = parent_id
    for i, s in enumerate(siblings):
        s.sort_order = i
    db.session.flush()


def _department_of(a, parent):
    """The department something placed under `parent` would be in (an Entry or None)."""
    if parent is None:
        return None
    return parent if parent.p.is_department else a.by_id.get(parent.department_id)


def _set_scope(a, e, scope):
    """The entry and all designations that follow it take the new scope. Nobody is dropped:
    "every project" is written out as the projects there are when it becomes per project."""
    if scope not in SCOPES:
        raise MisError("Choose whole organisation, whole company or per project")
    if scope == e.p.scope:
        return
    if scope == "organisation" and e.p.is_department:
        raise MisError("Only a post can be one person for the whole organisation")
    e.p.scope = scope
    ids = [x.p.id for x in a.entries if x.department_id == e.p.id] if e.p.is_department else [e.p.id]
    rows = OrgAssignment.query.filter(OrgAssignment.position_id.in_(ids or [-1])).all()
    if scope == "organisation":
        users = {x.user_id for x in rows}
        if len(users) > 1:
            raise MisError("Several people hold this post. Leave one of them first.")
        for x in rows:
            db.session.delete(x)
        db.session.flush()
        db.session.add_all([OrgAssignment(position_id=e.p.id, user_id=u) for u in users])
    elif scope == "project":
        for i in ids:
            _spell_out(i)
    db.session.flush()


@api
def add_position(data, user_id):
    """A designation: { kind: "designation", title, parentId, index?, userId?, all?, projectIds? }
       a department or a post (Admin 2): { kind, title, parentId, teamId, index?, icon?, scope }"""
    a = _access(user_id)
    _lock()
    kind, title = data.get("kind"), _clean_title(data.get("title"))
    if kind not in ("designation", "department"):
        raise MisError("kind must be designation or department")
    parent = _entry(a, data["parentId"]) if data.get("parentId") not in (None, "") else None
    department = None if kind == "department" else _department_of(a, parent)
    if department is None:
        _manager_only(a)
    elif not a.can_create_in(department):
        raise MisError("You can create designations only at your department's level or below", 403)

    team = department.p.team if department else _team(data.get("teamId"))
    _assert_free(a, kind, title, team)
    p = OrgPosition(kind=kind, team_id=team.id, updated_by=a.user_id,
                    icon=data.get("icon") if data.get("icon") in ICONS else "general")
    if kind == "department":
        p.name = title
    else:
        p.designation_id = _designation(title).id
    if department is None:
        p.scope = data.get("scope") if data.get("scope") in ("company", "project") else "project"
    db.session.add(p)
    db.session.flush()
    _put(p, parent.p.id if parent else None, parse_int(data.get("index"), "Place"))
    if kind == "designation":
        chart.adopt(p, a.user_id)
        if department is None and data.get("scope") == "organisation":
            fresh = Access(a.user_id)
            _set_scope(fresh, fresh.by_id[p.id], "organisation")
        chart.sync_roles([p.id])
        if data.get("userId") not in (None, ""):       # created together with its first person
            return set_assignment({**data, "positionId": p.id}, user_id)
    return _saved(f"{title} added", user_id, 201)


@api
def update_position(position_id, data, user_id):
    """Any of { title, icon, scope, teamId } — only what is sent. Inside a department only title."""
    a = _access(user_id)
    _lock()
    e = _entry(a, position_id)
    p = e.p
    if e.department_id is None:
        _manager_only(a)
    elif not a.can_shape(e):
        raise MisError("The designations are shared by all projects. Only HR working in all projects can change them.", 403)

    team = p.team
    if e.department_id is None and data.get("teamId") not in (None, "", p.team_id):
        team = _team(data["teamId"])
        if p.is_department and any(x.department_id == p.id for x in a.entries):
            raise MisError("Move the designations out of this department before changing its section")
    title = _clean_title(data["title"]) if "title" in data else e.name
    if title != e.name or team.id != p.team_id:
        _assert_free(a, p.kind, title, team, except_id=p.id)
        if p.is_department:
            p.name, p.team_id = title, team.id
        else:
            _change_slot(p, _designation(title).id, team.id, a.user_id)
    if e.department_id is None:
        if data.get("icon") in ICONS:
            p.icon = data["icon"]
        if data.get("scope"):
            _set_scope(a, e, data["scope"])
    p.updated_by = a.user_id
    chart.sync_roles([x.p.id for x in a.entries if x.p.id == p.id or x.department_id == p.id])
    return _saved("Saved", user_id)


def _change_slot(p, designation_id, team_id, user_id):
    """New name or section: people and page rights move along, in every project."""
    if (designation_id, team_id) == p.slot:
        return
    chart.drop_roles([i for (i,) in _slot_query(ProjectUserRole, *p.slot).with_entities(ProjectUserRole.id)])
    mine = {i for (i,) in _slot_query(DesigPerm, *p.slot).with_entities(DesigPerm.project_id).distinct()}
    _slot_query(DesigPerm, designation_id, team_id).filter(
        DesigPerm.project_id.in_(mine or {-1})).delete(synchronize_session=False)
    _slot_query(DesigPerm, *p.slot).update(
        {"designation_id": designation_id, "team_id": team_id}, synchronize_session=False)
    chart.follow_in_old_trees(p.slot, (designation_id, team_id))
    p.designation_id, p.team_id = designation_id, team_id
    db.session.flush()
    db.session.expire(p, ["designation", "team"])
    chart.adopt(p, user_id)


def _slot_query(model, designation_id, team_id):
    return model.query.filter(model.designation_id == designation_id, model.team_id == team_id)


@api
def place_position(position_id, data, user_id):
    """{ parentId, index? } — what is below it moves with it. HR moves designations between
    departments within its reach; departments and posts are moved by Admin 2."""
    a = _access(user_id)
    _lock()
    e = _entry(a, position_id)
    parent = _entry(a, data["parentId"]) if data.get("parentId") not in (None, "") else None
    cur = parent
    while cur is not None:
        if cur.p.id == e.p.id:
            raise MisError("Nothing can report to itself or to something below it")
        cur = a.by_id.get(cur.p.parent_id)
    if e.p.is_department and _department_of(a, parent) is not None and not parent.p.is_department:
        raise MisError("A department goes under a post or another department, not under a designation")
    department = None if e.p.is_department else _department_of(a, parent)
    if e.p.is_department or e.department_id is None or department is None:
        _manager_only(a)
    elif not (a.can_shape(e) and department.rank >= (a.all_rank or 0)):
        raise MisError("You can move designations only at your department's level or below", 403)

    below = _below(a, e)
    # a designation takes the section and the scope of the department it moves into
    moved = [x for x in [e, *below] if not x.p.is_department and x.department_id == e.department_id] if department else []
    for x in moved:
        if x.p.team_id != department.p.team_id:
            _assert_free(a, "designation", x.name, department.p.team, except_id=x.p.id)
            _change_slot(x.p, x.p.designation_id, department.p.team_id, a.user_id)
    if not e.p.is_department and department is None and e.department_id is not None:
        e.p.scope = e.scope                                           # it leaves its department: keeps the scope as its own
    _put(e.p, parent.p.id if parent else None, parse_int(data.get("index"), "Place"))
    e.p.updated_by = a.user_id
    if department and department.scope == "project":
        fresh = Access(a.user_id)
        for x in moved:
            _spell_out(fresh.by_id[x.p.id].p.id)
    chart.sync_roles([x.p.id for x in moved] or [e.p.id])
    return _saved("Moved", user_id)


def _spell_out(position_id):
    """"Every project" becomes the projects there are (the designation is per project now)."""
    projects = [i for (i,) in db.session.query(Project.id)]
    rows = OrgAssignment.query.filter_by(position_id=position_id).all()
    held = {(x.user_id, x.project_id) for x in rows}
    for x in [x for x in rows if x.project_id is None]:
        chart.insert_all(OrgAssignment, [
            {"position_id": position_id, "user_id": x.user_id, "project_id": p, "created_by": x.created_by}
            for p in projects if (x.user_id, p) not in held])
        db.session.delete(x)
    db.session.flush()


def _below(a, e):
    out, ids = [], {e.p.id}
    for x in a.entries:                                               # parents come before their children
        if x.p.parent_id in ids:
            ids.add(x.p.id)
            out.append(x)
    return out


@api
def delete_position(position_id, user_id):
    """A designation or post: its people lose it and its rights; what is below takes its place.
    A department has to be empty."""
    a = _access(user_id)
    _lock()
    e = _entry(a, position_id)
    p = e.p
    if e.department_id is None:
        _manager_only(a)
    elif not a.can_shape(e):
        raise MisError("The designations are shared by all projects. Only HR working in all projects can delete them.", 403)
    children = [x.p for x in a.entries if x.p.parent_id == p.id]
    if p.is_department and children:
        raise MisError("Move or delete what is inside this department first")

    order = []
    for x in a.entries:
        if x.p.parent_id == p.parent_id:
            order.extend(children if x.p.id == p.id else [x.p])
    for i, s in enumerate(order):
        s.parent_id, s.sort_order = p.parent_id, i
    if not p.is_department:
        chart.drop_roles([i for (i,) in _slot_query(ProjectUserRole, *p.slot).with_entities(ProjectUserRole.id)])
        _slot_query(DesigPerm, *p.slot).delete(synchronize_session=False)
        _slot_query(ProjectTeam, *p.slot).delete(synchronize_session=False)
        OrgAssignment.query.filter_by(position_id=p.id).delete(synchronize_session=False)
    db.session.flush()
    db.session.delete(p)
    return _saved(f"{e.name} deleted", user_id)


# ───────────────────── designations from before the chart ──────────────

@api
def list_old(user_id):
    """People still on a designation that is not on the chart, per project."""
    _manager_only(_access(user_id))
    known = chart.slots()
    out = {}
    for project, d, t, title, team, u, name in (
            db.session.query(Project, ProjectUserRole.designation_id, ProjectUserRole.team_id, Designation.name,
                             Team.team_type, User.id, User.username)
            .select_from(ProjectUserRole)
            .join(Project, Project.id == ProjectUserRole.project_id)
            .join(Designation, Designation.id == ProjectUserRole.designation_id)
            .join(Team, Team.id == ProjectUserRole.team_id)
            .join(User, User.id == ProjectUserRole.user_id)
            .order_by(Project.project_code, Designation.name, User.username)):
        if (d, t) in known:
            continue
        row = out.setdefault((project.id, d, t), {
            "projectId": project.id, "projectCode": project.project_code, "projectName": project.project_name,
            "designationId": d, "teamId": t, "title": title, "team": team, "people": []})
        row["people"].append({"userId": u, "name": name})
    return res("ok", list(out.values()))


@api
def move_old(data, user_id):
    """{ designationId, teamId, positionId, projectId? } — its people get this designation in that
    project (without projectId: in every project where the old one is used). In a project where
    the new designation has no rights yet, it takes over the old ones."""
    a = _access(user_id)
    _manager_only(a)
    e = _entry(a, data.get("positionId"))
    p = e.p
    if p.is_department or e.scope == "organisation":
        raise MisError("Choose a designation that people hold in projects")
    did, tid = (parse_int(data.get(k), k, allow_none=False) for k in ("designationId", "teamId"))
    only = parse_int(data.get("projectId"), "projectId")
    if (did, tid) in chart.slots():
        raise MisError("This designation is already on the chart")
    in_scope = lambda q, model: q.filter(model.project_id == only) if only else q.filter(model.project_id.isnot(None))
    old = in_scope(_slot_query(ProjectUserRole, did, tid), ProjectUserRole).all()
    if not old:
        raise MisError("This designation is not used any more. Reload the page.", 404)
    projects = {r.project_id for r in old}

    held = {(r.user_id, r.project_id) for r in OrgAssignment.query.filter_by(position_id=p.id)}
    chart.insert_all(OrgAssignment, [
        {"position_id": p.id, "user_id": u, "project_id": pid, "created_by": a.user_id}
        for u, pid in sorted({(r.user_id, r.project_id) for r in old if r.user_id is not None})
        if (u, None) not in held and (u, pid) not in held])
    chart.drop_roles([r.id for r in old])
    has_rights = {pid for (pid,) in _slot_query(DesigPerm, *p.slot).with_entities(DesigPerm.project_id).distinct()}
    old_rights = in_scope(_slot_query(DesigPerm, did, tid), DesigPerm)
    old_rights.filter(DesigPerm.project_id.in_(has_rights or {-1})).delete(synchronize_session=False)
    old_rights.update({"designation_id": p.designation_id, "team_id": p.team_id, "user_id": None},
                      synchronize_session=False)
    in_scope(_slot_query(ProjectTeam, did, tid), ProjectTeam).delete(synchronize_session=False)
    chart.follow_in_old_trees((did, tid), p.slot, projects)
    chart.sync_roles([p.id], projects)
    return _saved(f"Moved to {e.name}", user_id)

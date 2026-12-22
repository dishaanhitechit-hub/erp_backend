"""
Who is above / below whom, from the Organization Structure trees — used by MIS Tasks.

Rules (user decision, Dec 2026)
  * A person sees, assigns and edits tasks of everyone BELOW them in a project's tree:
    that project's tasks, and the tasks with no project (company level).
  * Nobody sees tasks of a person ABOVE them, even with a view-all permission. Only super
    admin is outside the tree.
  * Same level / different branch / not in the tree: the tree says nothing, the normal
    permissions decide.

Someone may hold several roles. If two people are above AND below each other inside one
project, the tree says nothing about the pair there. If A is above B in one project and below
in another, each project's own tasks follow its own tree and nobody gets the company-level ones.
"""
from collections import defaultdict

from flask import g
from sqlalchemy import and_, false, or_

from app.extensions import db
from app.models.orgStructure import OrgNode
from app.models.project_role import ProjectUserRole


class Relations:
    def __init__(self, below, above):
        self.below = below                                         # {project_id: {user_id}}
        self.above_any = set().union(*above.values()) if above else set()
        self.below_any = set().union(*below.values()) if below else set()
        self.below_company = self.below_any - self.above_any

    def verdict(self, owner_id, project_id):
        """True = the owner is below me (access) · False = above me (no access) · None = tree is silent."""
        under = self.below_company if project_id is None else self.below.get(project_id, ())
        if owner_id in under:
            return True
        return False if owner_id in self.above_any else None

    def granted_sql(self, owner_col, project_col):
        """SQL twin of `verdict is True`."""
        conds = [and_(project_col == pid, owner_col.in_(users)) for pid, users in self.below.items() if users]
        if self.below_company:
            conds.append(and_(project_col.is_(None), owner_col.in_(self.below_company)))
        return or_(*conds) if conds else false()

    def not_above_sql(self, owner_col):
        """Owner is not above me (rows without an owner stay). None when nobody is above."""
        if not self.above_any:
            return None
        return or_(owner_col.is_(None), owner_col.notin_(self.above_any))


def relations(user_id):
    """Relations of one user over every project they work in. Cached for the request."""
    cache = g.setdefault("_org_relations", {})
    if user_id not in cache:
        cache[user_id] = _build(user_id)
    return cache[user_id]


def _build(user_id):
    mine = db.session.query(ProjectUserRole.project_id).filter(ProjectUserRole.user_id == user_id)
    nodes = defaultdict(list)
    for n in (db.session.query(OrgNode.id, OrgNode.project_id, OrgNode.parent_id, OrgNode.designation_id,
                               OrgNode.team_id).filter(OrgNode.project_id.in_(mine))):
        nodes[n.project_id].append(n)
    if not nodes:
        return Relations({}, {})

    holders = defaultdict(set)                                     # (project, designation, team) → users
    for r in (db.session.query(ProjectUserRole.project_id, ProjectUserRole.designation_id, ProjectUserRole.team_id,
                               ProjectUserRole.user_id)
              .filter(ProjectUserRole.project_id.in_(list(nodes)), ProjectUserRole.user_id.isnot(None))):
        holders[(r.project_id, r.designation_id, r.team_id)].add(r.user_id)

    below, above = {}, {}
    for pid, rows in nodes.items():
        parent = {n.id: n.parent_id for n in rows}
        people = {n.id: holders[(pid, n.designation_id, n.team_id)] for n in rows}
        up, down = set(), set()
        for n in rows:
            chain = ancestors(n.id, parent)
            if user_id in people[n.id]:
                up.update(*(people[a] for a in chain))
            if any(user_id in people[a] for a in chain):
                down |= people[n.id]
        both = (up & down) | {user_id}
        above[pid], below[pid] = up - both, down - both
    return Relations(below, above)


def ancestors(node_id, parent):
    """Ids above a node, nearest first. `parent` = {node_id: parent_id}. Safe against a loop."""
    out, cur = [], parent.get(node_id)
    while cur is not None and cur not in out and cur != node_id:
        out.append(cur)
        cur = parent.get(cur)
    return out

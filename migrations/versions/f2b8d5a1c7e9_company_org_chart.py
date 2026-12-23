"""Company organization chart: org_positions, org_assignments, and the Admin 2 login type

  roles            + admin2 (IT & System Control: keeps departments and posts)
  org_positions    one chart for all projects: departments, posts, and the designations inside
                   the departments. Filled with the company's standard chart.
  org_assignments  who holds each designation in which project (NULL = every project)

Nobody loses access. An existing designation with the name and section of a post on the chart
becomes that post, with its people and rights. All others stay as they are until Admin 2 moves
them onto the chart. "HR Manager" (HO) and "Site HR" (SITE) are created with the Organization
Structure right in every project, now and for new ones, so HR can start working.

Revision ID: f2b8d5a1c7e9
Revises: d9a3f6c2e8b4
"""
import json

import sqlalchemy as sa
from alembic import op

revision = "f2b8d5a1c7e9"
down_revision = "d9a3f6c2e8b4"
branch_labels = None
depends_on = None

HO, SITE = "ho", "site"
DEPT, POST, JOB = "department", "designation", "designation"
HR_RIGHTS = ["org_structure.EDIT", "org_structure.VIEW"]


def _common(section, scope):
    """Departments that both the head office and every site have."""
    return [
        ("Planning & Billing", DEPT, section, "planning", scope, []),
        ("Finance & Accounts", DEPT, section, "finance", scope, []),
        ("Purchases & Store", DEPT, section, "purchase", scope, []),
        ("Plant & Machinery, Logistics", DEPT, section, "plant", scope, []),
        ("HR & Administration", DEPT, section, "hr", scope, [
            ("HR Manager" if section == HO else "Site HR", JOB, section, "hr", None, [])]),
    ]


# (name, kind, section, icon, scope, [below]) — scope: organisation | company | project
CHART = ("Managing Director (MD)", POST, HO, "director", "organisation", [
    ("Chief Executive Officer (CEO)", POST, HO, "director", "organisation", _common(HO, "company") + [
        ("Engineering", DEPT, HO, "engineering", "company", []),
        ("Health, Safety & Environment (HSE)", DEPT, HO, "safety", "company", []),
        ("IT & System Control", DEPT, HO, "it", "company", []),
        ("Business Development", DEPT, HO, "business", "company", []),
        ("Project Coordinator", POST, HO, "coordinator", "project", [
            ("Site In-charge / Project Manager", POST, SITE, "site", "project", [
                ("Execution Head", POST, SITE, "execution", "project", [
                    ("Supervision", DEPT, SITE, "supervision", "project", []),
                    ("QA/QC", DEPT, SITE, "quality", "project", []),
                    ("Health, Safety & Environment (HSE)", DEPT, SITE, "safety", "project", [])]),
            ] + _common(SITE, "project"))])])])


def _key(name):
    return " ".join(str(name or "").split()).lower()


def upgrade():
    op.create_table(
        "org_positions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("name", sa.String(100)),
        sa.Column("designation_id", sa.Integer(), sa.ForeignKey("designations.id")),
        sa.Column("team_id", sa.Integer(), sa.ForeignKey("teams.id"), nullable=False),
        sa.Column("parent_id", sa.Integer(), sa.ForeignKey("org_positions.id", ondelete="SET NULL")),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("scope", sa.String(12)),
        sa.Column("icon", sa.String(20), nullable=False, server_default="general"),
        sa.Column("default_rights", sa.Text()),
        sa.Column("updated_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("designation_id", "team_id", name="uq_org_position_slot"),
        sa.CheckConstraint("(kind = 'department' AND name IS NOT NULL AND designation_id IS NULL) "
                           "OR (kind = 'designation' AND designation_id IS NOT NULL)", name="ck_org_position_kind"),
    )
    op.create_index("ix_org_positions_parent_id", "org_positions", ["parent_id"])
    op.create_table(
        "org_assignments",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("position_id", sa.Integer(), sa.ForeignKey("org_positions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE")),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_org_assignments_user_id", "org_assignments", ["user_id"])
    op.create_index("ix_org_assignments_project_id", "org_assignments", ["project_id"])
    op.create_index("uq_org_assignment", "org_assignments",
                    ["position_id", "user_id", sa.text("COALESCE(project_id, 0)")], unique=True)
    # permission checks and project lists start from the person
    if "ix_project_user_roles_user" not in {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("project_user_roles")}:
        op.create_index("ix_project_user_roles_user", "project_user_roles", ["user_id", "project_id"])

    bind = op.get_bind()
    run = lambda sql, **kw: bind.execute(sa.text(sql), kw)
    run("INSERT INTO roles (name) SELECT 'admin2' WHERE NOT EXISTS (SELECT 1 FROM roles WHERE name = 'admin2')")

    teams = {_key(name): i for i, name in run("SELECT id, team_type FROM teams")}
    if HO not in teams or SITE not in teams:
        return                                  # an empty database: nothing to build on yet
    names = {}
    for i, name in run("SELECT id, name FROM designations ORDER BY id"):
        names.setdefault(_key(name), i)
    projects = [i for (i,) in run("SELECT id FROM projects")]

    def designation(name):
        if _key(name) not in names:
            run("INSERT INTO designations (name) VALUES (:n)", n=name)
            names[_key(name)] = run("SELECT id FROM designations WHERE name = :n", n=name).scalar()
        return names[_key(name)]

    def insert(**kw):
        run("INSERT INTO org_positions (kind, name, designation_id, team_id, parent_id, sort_order, scope, icon, "
            "default_rights) VALUES (:kind, :name, :d, :t, :parent, :sort, :scope, :icon, :rights)", **kw)
        return run("SELECT MAX(id) FROM org_positions").scalar()

    def add(node, parent_id, order):
        name, kind, section, icon, scope, below = node
        t = teams[section]
        if kind == DEPT:
            pid = insert(kind=kind, name=name, d=None, t=t, parent=parent_id, sort=order, scope=scope, icon=icon, rights=None)
        else:
            d = designation(name)
            held = {(u, p) for u, p in run(
                "SELECT user_id, project_id FROM project_user_roles WHERE designation_id = :d AND team_id = :t "
                "AND user_id IS NOT NULL AND project_id IS NOT NULL", d=d, t=t)}
            people = {u for u, _ in held}
            if scope == "organisation" and len(people) > 1:
                scope = "company"                       # several people now: Admin 2 decides who stays
            everywhere = scope == "organisation"
            is_hr = scope is None                       # the first designation of the HR departments
            pid = insert(kind=kind, name=None, d=d, t=t, parent=parent_id, sort=order, scope=scope, icon=icon,
                         rights=json.dumps(HR_RIGHTS) if is_hr else None)
            for user_id, project_id in ({(u, None) for u in people} if everywhere else held):
                run("INSERT INTO org_assignments (position_id, user_id, project_id) VALUES (:o, :u, :p)",
                    o=pid, u=user_id, p=project_id)
            if everywhere:
                for u, p in {(u, p) for u in people for p in projects} - held:
                    run("INSERT INTO project_user_roles (user_id, project_id, designation_id, team_id) "
                        "VALUES (:u, :p, :d, :t)", u=u, p=p, d=d, t=t)
            if is_hr:
                run("INSERT INTO project_designation_permissions (project_id, designation_id, team_id, page_id, action_id, "
                    "allowed) SELECT p.id, :d, :t, f.id, a.id, :y FROM projects p, feature_pages f, permission_actions a "
                    "WHERE f.page_code = 'org_structure' AND a.action_name IN ('VIEW', 'EDIT') AND NOT EXISTS ("
                    "SELECT 1 FROM project_designation_permissions x WHERE x.project_id = p.id AND x.designation_id = :d "
                    "AND x.team_id = :t AND x.page_id = f.id AND x.action_id = a.id)", d=d, t=t, y=True)
        for i, child in enumerate(below):
            add(child, pid, i)

    add(CHART, None, 0)


def downgrade():
    op.drop_index("ix_project_user_roles_user", table_name="project_user_roles")
    op.drop_table("org_assignments")
    op.drop_table("org_positions")
    # the admin2 role stays: users may have it

"""Designation names unique per project + section, and the reporting hierarchy

project_teams (one row = one designation of one project in HO or SITE):
  + name_key    normalised name; UNIQUE (project_id, team_id, name_key)
  + parent_id   the designation it reports to
  + sort_order  position among siblings, NULL = not placed in the hierarchy

Nothing is merged or deleted. Where a section already holds the same name twice,
the first keeps the key and the others get "<key>#dup<id>": both stay usable, the
page marks them as duplicates, and renaming or deleting one clears the mark.

Also adds the org_structure page row if missing, so its rights can be granted.

Designations that only have a project_user_roles row get their project_teams row
(without a user, so nobody's project list changes) — the page reads project_teams.

Revision ID: b8d4e1f7a3c6
Revises: c3f8b1d7e5a2
"""
import sqlalchemy as sa
from alembic import op

revision = "b8d4e1f7a3c6"
down_revision = "c3f8b1d7e5a2"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)
    have = {c["name"] for c in insp.get_columns("project_teams")}
    if "name_key" not in have:
        op.add_column("project_teams", sa.Column("name_key", sa.String(160), nullable=True))
    if "sort_order" not in have:
        op.add_column("project_teams", sa.Column("sort_order", sa.Integer(), nullable=True))
    if "parent_id" not in have:
        op.add_column("project_teams", sa.Column("parent_id", sa.Integer(), nullable=True))
        op.create_foreign_key("fk_project_teams_parent", "project_teams", "project_teams",
                              ["parent_id"], ["id"], ondelete="SET NULL")

    bind.execute(sa.text("""
        INSERT INTO project_teams (project_id, designation_id, team_id)
        SELECT DISTINCT r.project_id, r.designation_id, r.team_id
        FROM project_user_roles r
        WHERE r.project_id IS NOT NULL AND r.designation_id IS NOT NULL AND r.team_id IS NOT NULL
          AND NOT EXISTS (
            SELECT 1 FROM project_teams t
            WHERE t.project_id = r.project_id AND t.designation_id = r.designation_id
              AND t.team_id = r.team_id)
    """))

    seen = set()
    rows = bind.execute(sa.text("""
        SELECT t.id, t.project_id, t.team_id, d.name
        FROM project_teams t JOIN designations d ON d.id = t.designation_id
        ORDER BY t.id
    """)).fetchall()
    for row_id, project_id, team_id, name in rows:
        # same rule as app.models.team.designation_key
        key = " ".join(str(name or "").split()).lower()
        if (project_id, team_id, key) in seen:
            key = f"{key}#dup{row_id}"
        seen.add((project_id, team_id, key))
        bind.execute(sa.text("UPDATE project_teams SET name_key = :k WHERE id = :i"),
                     {"k": key, "i": row_id})

    if "uq_project_team_name" not in {c["name"] for c in insp.get_unique_constraints("project_teams")}:
        op.create_unique_constraint("uq_project_team_name", "project_teams",
                                    ["project_id", "team_id", "name_key"])
    if "idx_project_teams_parent" not in {i["name"] for i in insp.get_indexes("project_teams")}:
        op.create_index("idx_project_teams_parent", "project_teams", ["parent_id"])

    # HR > Organization Structure: the page row its VIEW / EDIT rights hang on
    sub_id = bind.execute(sa.text(
        "SELECT submodule_id FROM feature_pages WHERE page_code IN "
        "('employee_management', 'hr_attendance', 'leave', 'recruitment') ORDER BY id LIMIT 1")).scalar()
    if sub_id is not None:
        bind.execute(sa.text(
            "INSERT INTO feature_pages (submodule_id, page_name, page_code, route_path, is_menu_visible, sort_order) "
            "SELECT :s, 'Organization Structure', 'org_structure', '/hr-management/org-structure', TRUE, 0 "
            "WHERE NOT EXISTS (SELECT 1 FROM feature_pages WHERE page_code = 'org_structure')"), {"s": sub_id})


def downgrade():
    op.drop_index("idx_project_teams_parent", table_name="project_teams")
    op.drop_constraint("uq_project_team_name", "project_teams", type_="unique")
    op.drop_constraint("fk_project_teams_parent", "project_teams", type_="foreignkey")
    op.drop_column("project_teams", "parent_id")
    op.drop_column("project_teams", "sort_order")
    op.drop_column("project_teams", "name_key")

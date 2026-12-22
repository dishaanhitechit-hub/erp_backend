"""Organization Structure: org_nodes (role tree per project) + its permission page

Revision ID: 5cfae9a2640f
Revises: c3f8b1d7e5a2
Create Date: 2026-12-22
"""
from alembic import op
import sqlalchemy as sa

revision = "5cfae9a2640f"
down_revision = "c3f8b1d7e5a2"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "org_nodes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("designation_id", sa.Integer(), sa.ForeignKey("designations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("team_id", sa.Integer(), sa.ForeignKey("teams.id", ondelete="CASCADE"), nullable=True),
        sa.Column("parent_id", sa.Integer(), sa.ForeignKey("org_nodes.id", ondelete="SET NULL"), nullable=True),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_org_nodes_project_id", "org_nodes", ["project_id"])
    op.create_index("ix_org_nodes_parent_id", "org_nodes", ["parent_id"])
    op.create_index("uq_org_nodes_role", "org_nodes",
                    ["project_id", "designation_id", sa.text("COALESCE(team_id, 0)")], unique=True)

    # permission page, next to the other HR pages, so it can be granted in Role & Designation
    conn = op.get_bind()
    sub_id = conn.execute(sa.text(
        "SELECT submodule_id FROM feature_pages "
        "WHERE page_code IN ('it_office_asset','travel_expense','circular','notice','employee_management') "
        "ORDER BY id LIMIT 1")).scalar()
    if sub_id is not None:
        conn.execute(sa.text(
            "INSERT INTO feature_pages (submodule_id, page_name, page_code, route_path, is_menu_visible, sort_order) "
            "SELECT :s, 'Organization Structure', 'org_structure', '/hr-management/org-structure', TRUE, 0 "
            "WHERE NOT EXISTS (SELECT 1 FROM feature_pages WHERE page_code = 'org_structure')"), {"s": sub_id})


def downgrade():
    op.drop_table("org_nodes")
    # the feature page is kept on purpose (role permissions may reference it)

"""Financial KRA: yearly sheets, goals, history, and the permission page

Revision ID: d9a3f6c2e8b4
Revises: c7e5a1b8d3f2
Create Date: 2026-12-23
"""
from alembic import op
import sqlalchemy as sa

revision = "d9a3f6c2e8b4"
down_revision = "c7e5a1b8d3f2"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "hr_kra_sheets",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("employee_id", sa.Integer(), sa.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False),
        sa.Column("fy", sa.String(10), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("final_score", sa.Numeric(6, 2)),
        sa.Column("created_by", sa.String(100)),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
        sa.Column("closed_at", sa.DateTime()),
        sa.UniqueConstraint("employee_id", "fy", name="uq_hr_kra_sheet"),
    )
    op.create_index("ix_hr_kra_sheets_employee_id", "hr_kra_sheets", ["employee_id"])
    op.create_index("ix_hr_kra_sheets_fy", "hr_kra_sheets", ["fy"])
    op.create_table(
        "hr_kra_items",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("sheet_id", sa.Integer(), sa.ForeignKey("hr_kra_sheets.id", ondelete="CASCADE"), nullable=False),
        sa.Column("sl_no", sa.Integer(), nullable=False),
        sa.Column("area", sa.String(150), nullable=False),
        sa.Column("measure", sa.String(300), nullable=False),
        sa.Column("unit", sa.String(10), nullable=False),
        sa.Column("lower_is_better", sa.Boolean(), nullable=False),
        sa.Column("target", sa.Numeric(18, 2), nullable=False),
        sa.Column("weight", sa.Numeric(5, 2), nullable=False),
        sa.Column("source", sa.String(30), nullable=False),
        sa.Column("projects", sa.Text()),
        sa.Column("self_actual", sa.Numeric(18, 2)),
        sa.Column("self_remark", sa.Text()),
        sa.Column("manager_actual", sa.Numeric(18, 2)),
        sa.Column("manager_remark", sa.Text()),
        sa.Column("final_actual", sa.Numeric(18, 2)),
        sa.Column("final_score", sa.Numeric(6, 2)),
    )
    op.create_index("ix_hr_kra_items_sheet_id", "hr_kra_items", ["sheet_id"])
    op.create_table(
        "hr_kra_history",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("sheet_id", sa.Integer(), sa.ForeignKey("hr_kra_sheets.id", ondelete="CASCADE"), nullable=False),
        sa.Column("action", sa.String(60), nullable=False),
        sa.Column("comment", sa.Text()),
        sa.Column("done_by", sa.String(100)),
        sa.Column("done_at", sa.DateTime(), server_default=sa.func.now()),
    )
    op.create_index("ix_hr_kra_history_sheet_id", "hr_kra_history", ["sheet_id"])

    # the right can only be given when the page row exists (circular / notice rows exist from the last migration)
    op.get_bind().execute(sa.text(
        "INSERT INTO feature_pages (submodule_id, page_name, page_code, route_path, is_menu_visible, sort_order) "
        "SELECT submodule_id, 'Financial KRA', 'fy_kra', '/hr-management/reports/fy-kra', TRUE, 99 FROM feature_pages "
        "WHERE page_code IN ('performance_appraisal', 'circular') "
        "AND NOT EXISTS (SELECT 1 FROM feature_pages WHERE page_code = 'fy_kra') "
        "ORDER BY (page_code = 'circular') LIMIT 1"))


def downgrade():
    op.drop_table("hr_kra_history")
    op.drop_table("hr_kra_items")
    op.drop_table("hr_kra_sheets")

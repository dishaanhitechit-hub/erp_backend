"""Attendance: sites belong to a project, check-ins outside every site wait for HR, sites can be deleted

Revision ID: a4f7c2e9d5b1
Revises: e7b3d9a5c1f4
Create Date: 2026-12-28
"""
from alembic import op
import sqlalchemy as sa

revision = "a4f7c2e9d5b1"
down_revision = "e7b3d9a5c1f4"
branch_labels = None
depends_on = None

S, A = "hr_attendance_sites", "hr_attendance"


def upgrade():
    op.add_column(S, sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", name="fk_hr_site_project")))
    op.add_column(S, sa.Column("deleted_at", sa.DateTime()))
    op.create_index("ix_hr_attendance_sites_project_id", S, ["project_id"])
    op.add_column(A, sa.Column("check_in_place", sa.Text()))
    op.add_column(A, sa.Column("check_out_place", sa.Text()))
    op.add_column(A, sa.Column("site_warning", sa.String(10)))
    op.add_column(A, sa.Column("site_warning_reason", sa.Text()))
    op.add_column(A, sa.Column("site_warning_by", sa.Integer(), sa.ForeignKey("users.id", name="fk_hr_att_warning_by")))
    op.add_column(A, sa.Column("site_warning_at", sa.DateTime()))
    op.create_index("ix_hr_attendance_site_warning", A, ["site_warning"])


def downgrade():
    op.drop_index("ix_hr_attendance_site_warning", A)
    for c in ("site_warning_at", "site_warning_by", "site_warning_reason", "site_warning", "check_out_place", "check_in_place"):
        op.drop_column(A, c)
    op.drop_index("ix_hr_attendance_sites_project_id", S)
    op.drop_column(S, "deleted_at")
    op.drop_column(S, "project_id")

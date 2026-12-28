"""Attendance: one phone per employee, optional selfie at check-in / check-out

Revision ID: e7b3d9a5c1f4
Revises: d2b7f4a9c1e8
Create Date: 2026-12-27
"""
from alembic import op
import sqlalchemy as sa

revision = "e7b3d9a5c1f4"
down_revision = "d2b7f4a9c1e8"
branch_labels = None
depends_on = None

T = "hr_attendance_devices"


def upgrade():
    op.add_column("hr_attendance", sa.Column("check_in_selfie", sa.Text()))
    op.add_column("hr_attendance", sa.Column("check_out_selfie", sa.Text()))
    op.create_table(
        T,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("employee_id", sa.Integer(), sa.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False),
        sa.Column("device_hash", sa.String(64), nullable=False),
        sa.Column("model", sa.String(120)),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("reason", sa.Text()),
        sa.Column("remarks", sa.Text()),
        sa.Column("decided_by", sa.Integer(), sa.ForeignKey("users.id")),
        sa.Column("decided_at", sa.DateTime()),
        sa.Column("last_used_at", sa.DateTime()),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
    )
    op.create_index("ix_hr_attendance_devices_employee_id", T, ["employee_id"])
    op.create_index("ix_hr_attendance_devices_device_hash", T, ["device_hash"])
    op.create_index("uq_hr_att_device_phone", T, ["device_hash"], unique=True, postgresql_where=sa.text("status = 'Active'"))
    op.create_index("uq_hr_att_device_employee", T, ["employee_id"], unique=True, postgresql_where=sa.text("status = 'Active'"))
    op.create_index("uq_hr_att_device_pending", T, ["employee_id"], unique=True, postgresql_where=sa.text("status = 'Pending'"))


def downgrade():
    op.drop_table(T)
    op.drop_column("hr_attendance", "check_out_selfie")
    op.drop_column("hr_attendance", "check_in_selfie")

"""Attendance follows the office timing: minutes late, minutes early and lunch taken off, per day

Revision ID: c8e2a5d7f1b4
Revises: b6d1e8f3a9c2
Create Date: 2026-12-29
"""
from alembic import op
import sqlalchemy as sa

revision = "c8e2a5d7f1b4"
down_revision = "b6d1e8f3a9c2"
branch_labels = None
depends_on = None

COLUMNS = ("late_minutes", "early_minutes", "lunch_minutes")


def upgrade():
    for c in COLUMNS:
        op.add_column("hr_attendance", sa.Column(c, sa.Integer()))


def downgrade():
    for c in reversed(COLUMNS):
        op.drop_column("hr_attendance", c)

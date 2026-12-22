"""MIS Daily Task Report: completed quantity per person, task and day (% done = completed / job qty)

Revision ID: 84d5f288d2f5
Revises: 687f722357fd
Create Date: 2026-12-22
"""
from alembic import op
import sqlalchemy as sa

revision = "84d5f288d2f5"
down_revision = "687f722357fd"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("mis_task_day_logs", sa.Column("done_qty", sa.Numeric(12, 2), nullable=True))


def downgrade():
    op.drop_column("mis_task_day_logs", "done_qty")

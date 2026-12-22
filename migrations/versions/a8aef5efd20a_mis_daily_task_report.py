"""MIS Daily Task Report: task type / job qty / job unit, and one day record per person and task

Revision ID: a8aef5efd20a
Revises: 5cfae9a2640f
Create Date: 2026-12-22
"""
from alembic import op
import sqlalchemy as sa

revision = "a8aef5efd20a"
down_revision = "5cfae9a2640f"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("mis_tasks", sa.Column("task_type", sa.String(20), nullable=True))
    op.add_column("mis_tasks", sa.Column("job_qty", sa.Numeric(12, 2), nullable=True))
    op.add_column("mis_tasks", sa.Column("job_unit", sa.String(50), nullable=True))
    op.create_table(
        "mis_task_day_logs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("task_id", sa.Integer(), sa.ForeignKey("mis_tasks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("log_date", sa.Date(), nullable=False),
        sa.Column("start_time", sa.Time(), nullable=True),
        sa.Column("end_time", sa.Time(), nullable=True),
        sa.Column("progress", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("task_id", "user_id", "log_date", name="uq_mis_task_day_log"),
    )
    op.create_index("ix_mis_task_day_logs_user_date", "mis_task_day_logs", ["user_id", "log_date"])


def downgrade():
    op.drop_table("mis_task_day_logs")
    op.drop_column("mis_tasks", "job_unit")
    op.drop_column("mis_tasks", "job_qty")
    op.drop_column("mis_tasks", "task_type")

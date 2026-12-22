"""MIS Tasks redesign: repeating tasks, organisation tasks (accept, reschedule), handover order in team tasks

Revision ID: c58da46de48c
Revises: 84d5f288d2f5
Create Date: 2026-12-22
"""
from alembic import op
import sqlalchemy as sa

revision = "c58da46de48c"
down_revision = "84d5f288d2f5"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "mis_task_series",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id")),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("template", sa.JSON(), nullable=False),
        sa.Column("rule", sa.JSON(), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date()),
        sa.Column("max_count", sa.Integer()),
        sa.Column("start_time", sa.Time()),
        sa.Column("due_time", sa.Time()),
        sa.Column("due_after_days", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("generated_to", sa.Date()),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_mis_task_series_user_id", "mis_task_series", ["user_id"])

    op.create_table(
        "mis_task_reschedules",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("task_id", sa.Integer(), sa.ForeignKey("mis_tasks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("requested_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("reason", sa.Text()),
        sa.Column("old_schedule", sa.JSON(), nullable=False),
        sa.Column("new_schedule", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("decided_by", sa.Integer(), sa.ForeignKey("users.id")),
        sa.Column("decided_at", sa.DateTime()),
        sa.Column("decision_note", sa.Text()),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_mis_task_reschedules_task_id", "mis_task_reschedules", ["task_id"])
    op.create_index("ix_mis_task_reschedules_status", "mis_task_reschedules", ["status"])

    op.add_column("mis_tasks", sa.Column("is_sequential", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("mis_tasks", sa.Column("assigned_by", sa.Integer(), nullable=True))
    op.add_column("mis_tasks", sa.Column("accept_status", sa.String(10), nullable=True))
    op.add_column("mis_tasks", sa.Column("accepted_at", sa.DateTime(), nullable=True))
    op.add_column("mis_tasks", sa.Column("series_id", sa.Integer(), nullable=True))
    op.add_column("mis_tasks", sa.Column("occurrence_date", sa.Date(), nullable=True))
    op.create_foreign_key("fk_mis_tasks_assigned_by", "mis_tasks", "users", ["assigned_by"], ["id"])
    op.create_foreign_key("fk_mis_tasks_series_id", "mis_tasks", "mis_task_series", ["series_id"], ["id"])
    op.create_index("ix_mis_tasks_assigned_by", "mis_tasks", ["assigned_by"])
    op.create_unique_constraint("uq_mis_task_series_date", "mis_tasks", ["series_id", "occurrence_date"])
    op.add_column("mis_task_members", sa.Column("seq", sa.Integer(), nullable=False, server_default="0"))


def downgrade():
    op.drop_column("mis_task_members", "seq")
    op.drop_constraint("uq_mis_task_series_date", "mis_tasks", type_="unique")
    op.drop_index("ix_mis_tasks_assigned_by", "mis_tasks")
    op.drop_constraint("fk_mis_tasks_series_id", "mis_tasks", type_="foreignkey")
    op.drop_constraint("fk_mis_tasks_assigned_by", "mis_tasks", type_="foreignkey")
    for c in ("occurrence_date", "series_id", "accepted_at", "accept_status", "assigned_by", "is_sequential"):
        op.drop_column("mis_tasks", c)
    op.drop_table("mis_task_reschedules")
    op.drop_table("mis_task_series")

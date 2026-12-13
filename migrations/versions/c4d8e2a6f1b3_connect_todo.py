"""connect_todo: personal "whom to connect, when" list with reminders

Revision ID: c4d8e2a6f1b3
Revises: f3a1c9d7e2b4
Create Date: 2026-12-13

New table only; no changes to existing data.
"""
from alembic import op
import sqlalchemy as sa

revision = "c4d8e2a6f1b3"
down_revision = "f3a1c9d7e2b4"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "connect_todo",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("contact_name", sa.String(150), nullable=False),
        sa.Column("contact_phone", sa.String(20), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("linked_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("remind_at", sa.DateTime(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="OPEN"),
        sa.Column("update_note", sa.Text(), nullable=True),
        sa.Column("done_at", sa.DateTime(), nullable=True),
        sa.Column("parent_id", sa.Integer(), sa.ForeignKey("connect_todo.id", ondelete="SET NULL"), nullable=True),
        sa.Column("reminded_before_at", sa.DateTime(), nullable=True),
        sa.Column("reminded_on_time_at", sa.DateTime(), nullable=True),
        sa.Column("is_deleted", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint("status IN ('OPEN', 'DONE', 'CANCELLED')", name="ck_connect_todo_status"),
    )
    op.create_index("ix_connect_todo_user_id", "connect_todo", ["user_id"])
    op.create_index("ix_connect_todo_due", "connect_todo", ["status", "remind_at"])


def downgrade():
    op.drop_index("ix_connect_todo_due", table_name="connect_todo")
    op.drop_index("ix_connect_todo_user_id", table_name="connect_todo")
    op.drop_table("connect_todo")

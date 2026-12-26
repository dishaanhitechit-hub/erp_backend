"""Master ID: 'master' global role + who entered whose account + changes made while inside

Revision ID: c4e8a1f7d3b6
Revises: a9d4c7e2b6f1
Create Date: 2026-12-26
"""
from alembic import op
import sqlalchemy as sa

revision = "c4e8a1f7d3b6"
down_revision = "a9d4c7e2b6f1"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        "INSERT INTO roles (name) SELECT 'master' "
        "WHERE NOT EXISTS (SELECT 1 FROM roles WHERE name = 'master')"
    )
    op.create_table(
        "master_sessions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("master_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("target_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("parent_sid", sa.String(36), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("ended_at", sa.DateTime()),
        sa.Column("end_reason", sa.String(20)),
        sa.Column("ip_address", sa.String(100)),
        sa.Column("user_agent", sa.String(300)),
    )
    for c in ("master_user_id", "target_user_id", "parent_sid", "started_at"):
        op.create_index(f"ix_master_sessions_{c}", "master_sessions", [c])
    op.create_table(
        "master_session_actions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("session_id", sa.Integer(), sa.ForeignKey("master_sessions.id"), nullable=False),
        sa.Column("at", sa.DateTime(), nullable=False),
        sa.Column("method", sa.String(10), nullable=False),
        sa.Column("path", sa.String(300), nullable=False),
        sa.Column("blocked", sa.Boolean(), nullable=False),
        sa.Column("status_code", sa.Integer()),
        sa.Column("record_id", sa.String(50)),
    )
    op.create_index("ix_master_session_actions_session_id", "master_session_actions", ["session_id"])


def downgrade():
    op.drop_table("master_session_actions")
    op.drop_table("master_sessions")
    op.execute(
        "DELETE FROM roles WHERE name = 'master' "
        "AND NOT EXISTS (SELECT 1 FROM users u WHERE u.global_role_id = roles.id)"
    )

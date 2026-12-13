"""connect_todo: linked person — an ERP user or just a typed name

Revision ID: d7b3f9a2c5e8
Revises: c4d8e2a6f1b3
Create Date: 2026-12-13

Adds linked_user_id (ERP user) and linked_name (anyone else, free text).
Skips a column that already exists, so it is safe on every database.
"""
from alembic import op
import sqlalchemy as sa

revision = "d7b3f9a2c5e8"
down_revision = "c4d8e2a6f1b3"
branch_labels = None
depends_on = None


def _cols():
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns("connect_todo")}


def upgrade():
    have = _cols()
    if "linked_user_id" not in have:
        op.add_column("connect_todo", sa.Column("linked_user_id", sa.Integer(), nullable=True))
        op.create_foreign_key("fk_connect_todo_linked_user", "connect_todo", "users",
                              ["linked_user_id"], ["id"], ondelete="SET NULL")
    if "linked_name" not in have:
        op.add_column("connect_todo", sa.Column("linked_name", sa.String(150), nullable=True))


def downgrade():
    have = _cols()
    if "linked_name" in have:
        op.drop_column("connect_todo", "linked_name")
    if "linked_user_id" in have:
        op.drop_column("connect_todo", "linked_user_id")

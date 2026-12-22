"""Organization Structure look: how many levels below the senior, and where the people below are drawn

Revision ID: 687f722357fd
Revises: d2d94deabb6c
Create Date: 2026-12-22
"""
from alembic import op
import sqlalchemy as sa

revision = "687f722357fd"
down_revision = "d2d94deabb6c"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("org_nodes", sa.Column("level_gap", sa.Integer(), nullable=False, server_default="1"))
    op.add_column("org_nodes", sa.Column("child_side", sa.String(10), nullable=True))


def downgrade():
    op.drop_column("org_nodes", "child_side")
    op.drop_column("org_nodes", "level_gap")

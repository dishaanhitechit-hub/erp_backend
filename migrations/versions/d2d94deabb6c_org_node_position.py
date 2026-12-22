"""Organization Structure canvas: where a card was dragged to

Revision ID: d2d94deabb6c
Revises: 2f157fcf1e68
Create Date: 2026-12-22
"""
from alembic import op
import sqlalchemy as sa

revision = "d2d94deabb6c"
down_revision = "2f157fcf1e68"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("org_nodes", sa.Column("offset_x", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("org_nodes", sa.Column("offset_y", sa.Integer(), nullable=False, server_default="0"))


def downgrade():
    op.drop_column("org_nodes", "offset_y")
    op.drop_column("org_nodes", "offset_x")

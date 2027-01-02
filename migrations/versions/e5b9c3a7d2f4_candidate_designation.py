"""candidates: designation (the post they are for), for the candidate database

Revision ID: e5b9c3a7d2f4
Revises: d7b2f9a4c8e3
Create Date: 2027-01-02
"""
from alembic import op
import sqlalchemy as sa

revision = "e5b9c3a7d2f4"
down_revision = "d7b2f9a4c8e3"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("candidates", sa.Column("designation", sa.String(length=150), nullable=True))


def downgrade():
    op.drop_column("candidates", "designation")

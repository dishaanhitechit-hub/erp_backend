"""job_openings: optional assessment; candidates: the answer sent with a website application

Revision ID: a6e2c9f4d1b8
Revises: f4c1d7a9b3e6
Create Date: 2026-12-23
"""
from alembic import op
import sqlalchemy as sa

revision = "a6e2c9f4d1b8"
down_revision = "f4c1d7a9b3e6"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("job_openings") as b:
        b.add_column(sa.Column("assessment", sa.Text(), nullable=True))
        b.add_column(sa.Column("assessment_required", sa.Boolean(), nullable=False, server_default=sa.false()))
    with op.batch_alter_table("candidates") as b:
        b.add_column(sa.Column("assessment_answer", sa.Text(), nullable=True))


def downgrade():
    with op.batch_alter_table("candidates") as b:
        b.drop_column("assessment_answer")
    with op.batch_alter_table("job_openings") as b:
        b.drop_column("assessment_required")
        b.drop_column("assessment")

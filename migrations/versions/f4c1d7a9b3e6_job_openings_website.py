"""job_openings: show on the website careers page, requirements, show salary

Existing vacancies stay off the website until HR switches them on.

Revision ID: f4c1d7a9b3e6
Revises: e3b9d5f1a7c2
Create Date: 2026-12-23
"""
from alembic import op
import sqlalchemy as sa

revision = "f4c1d7a9b3e6"
down_revision = "e3b9d5f1a7c2"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("job_openings") as b:
        b.add_column(sa.Column("show_on_website", sa.Boolean(), nullable=False, server_default=sa.false()))
        b.add_column(sa.Column("show_salary", sa.Boolean(), nullable=False, server_default=sa.false()))
        b.add_column(sa.Column("requirements", sa.Text(), nullable=True))


def downgrade():
    with op.batch_alter_table("job_openings") as b:
        b.drop_column("requirements")
        b.drop_column("show_salary")
        b.drop_column("show_on_website")

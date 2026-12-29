"""HR login gets its own mail ID and password (no more User | HR choice on the login screen)

Revision ID: d3f9b6c1e8a7
Revises: c8e2a5d7f1b4
Create Date: 2026-12-29
"""
from alembic import op
import sqlalchemy as sa

revision = "d3f9b6c1e8a7"
down_revision = "c8e2a5d7f1b4"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("users", sa.Column("hr_login_email", sa.String(120)))
    op.add_column("users", sa.Column("hr_password_hash", sa.Text()))
    op.create_unique_constraint("uq_users_hr_login_email", "users", ["hr_login_email"])


def downgrade():
    op.drop_constraint("uq_users_hr_login_email", "users", type_="unique")
    op.drop_column("users", "hr_password_hash")
    op.drop_column("users", "hr_login_email")

"""users.date_of_birth and users.gender, for logins that have no employee record

A login linked to an employee keeps both on the employee (HR's record); see
app/modules/hr/employee/personal.py.

Revision ID: a9d4c7e2b6f1
Revises: f2b8d5a1c7e9
Create Date: 2026-12-24
"""
from alembic import op
import sqlalchemy as sa

revision = "a9d4c7e2b6f1"
down_revision = "f2b8d5a1c7e9"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("users", schema=None) as batch_op:
        batch_op.add_column(sa.Column("date_of_birth", sa.Date(), nullable=True))
        batch_op.add_column(sa.Column("gender", sa.String(length=20), nullable=True))


def downgrade():
    with op.batch_alter_table("users", schema=None) as batch_op:
        batch_op.drop_column("gender")
        batch_op.drop_column("date_of_birth")

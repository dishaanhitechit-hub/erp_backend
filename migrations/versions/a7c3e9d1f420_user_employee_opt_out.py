"""users.employee_opt_out: login deliberately without an employee record

Revision ID: a7c3e9d1f420
Revises: f28050b9dd94
Create Date: 2026-12-10
"""
from alembic import op
import sqlalchemy as sa

revision = "a7c3e9d1f420"
down_revision = "f28050b9dd94"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("users", schema=None) as batch_op:
        batch_op.add_column(sa.Column("employee_opt_out", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade():
    with op.batch_alter_table("users", schema=None) as batch_op:
        batch_op.drop_column("employee_opt_out")

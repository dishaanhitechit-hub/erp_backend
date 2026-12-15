"""guest global role (company details masked for these users)

Revision ID: f4c2a8e6b1d3
Revises: e7b3c1a9d5f2
Create Date: 2026-12-15
"""
from alembic import op

revision = "f4c2a8e6b1d3"
down_revision = "e7b3c1a9d5f2"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        "INSERT INTO roles (name) SELECT 'guest' "
        "WHERE NOT EXISTS (SELECT 1 FROM roles WHERE name = 'guest')"
    )


def downgrade():
    op.execute(
        "DELETE FROM roles WHERE name = 'guest' "
        "AND NOT EXISTS (SELECT 1 FROM users u WHERE u.global_role_id = roles.id)"
    )

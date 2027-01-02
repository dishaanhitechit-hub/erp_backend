"""ai usage: pages read, for a document reader that is billed per page

Revision ID: a9d4e7c2b6f1
Revises: f6c1d8b4a7e2
Create Date: 2027-01-02 23:50:00.000000

"""
from alembic import op
import sqlalchemy as sa

revision = 'a9d4e7c2b6f1'
down_revision = 'f6c1d8b4a7e2'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('ai_usage', sa.Column('pages', sa.Integer(), nullable=True))


def downgrade():
    op.drop_column('ai_usage', 'pages')

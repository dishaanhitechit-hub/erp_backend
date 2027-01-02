"""a document on debit and credit notes: one file, not required

Revision ID: f1a7d3c5e9b4
Revises: a9d4c7e2f5b1
Create Date: 2027-01-02 14:30:00
"""
from alembic import op
import sqlalchemy as sa

revision = 'f1a7d3c5e9b4'
down_revision = 'a9d4c7e2f5b1'
branch_labels = None
depends_on = None

TABLES = ("debit_note_master", "credit_note_master")


def upgrade():
    for table in TABLES:
        op.add_column(table, sa.Column("attachment", sa.Text(), nullable=True))


def downgrade():
    for table in TABLES:
        op.drop_column(table, "attachment")

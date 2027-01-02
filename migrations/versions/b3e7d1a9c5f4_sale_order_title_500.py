"""sale order title: 200 -> 500 characters

Long work order titles were refused by the database. Budget and L1 schedule keep a copy of the title, so
theirs are widened too (the Uncertified Statement already has 500).

Revision ID: b3e7d1a9c5f4
Revises: f1a7d3c5e9b4
Create Date: 2027-01-02 17:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

revision = 'b3e7d1a9c5f4'
down_revision = 'f1a7d3c5e9b4'
branch_labels = None
depends_on = None

COLUMNS = (('og_sale_order_master', 'order_title', False),
           ('budget_master', 'sale_order_title', True),
           ('plan_l1_schedules', 'sale_order_title', True))


def upgrade():
    for table, column, nullable in COLUMNS:
        op.alter_column(table, column, existing_type=sa.String(200), type_=sa.String(500), existing_nullable=nullable)


def downgrade():
    for table, column, nullable in COLUMNS:
        op.alter_column(table, column, existing_type=sa.String(500), type_=sa.String(200), existing_nullable=nullable,
                        postgresql_using=f'left({column}, 200)')

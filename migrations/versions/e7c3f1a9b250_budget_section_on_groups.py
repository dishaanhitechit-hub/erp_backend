"""budget section on group / sub-group master

Revision ID: e7c3f1a9b250
Revises: a612b1e824d3
Create Date: 2026-12-12

Adds group_master.budget_section and sub_group_master.budget_section, and
flags today's budget sources so the Budget screen keeps working:
  sub-groups ME, SE           → direct_expenses   (Material / Service Expenses)
  sub-group  PSE              → project_overhead  (Project /Site Expenses)
  sub-group  EO               → employee_overhead
  group  "Direct Expenses"    → direct_expenses (covers CCs placed straight in the
                                 group and any new sub-group under it)
The old P&L groups "Project Overhead" / "Employee Overhead" are NOT flagged:
they are leftovers (the real ones are sub-groups of Indirect Expenses) and can
be deleted once nothing uses them.
From then on the flags in the master decide; codes and names no longer matter.
"""
from alembic import op
import sqlalchemy as sa

revision = "e7c3f1a9b250"
down_revision = "a612b1e824d3"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("group_master", sa.Column("budget_section", sa.String(30), nullable=True))
    op.add_column("sub_group_master", sa.Column("budget_section", sa.String(30), nullable=True))
    op.execute("UPDATE sub_group_master SET budget_section='direct_expenses' WHERE fixed_code IN ('ME','SE')")
    op.execute("UPDATE sub_group_master SET budget_section='project_overhead' WHERE fixed_code = 'PSE'")
    op.execute("UPDATE sub_group_master SET budget_section='employee_overhead' WHERE fixed_code = 'EO'")
    op.execute("UPDATE group_master SET budget_section='direct_expenses' "
               "WHERE group_name = 'Direct Expenses' AND head_under = 'Profit & Loss'")


def downgrade():
    op.drop_column("sub_group_master", "budget_section")
    op.drop_column("group_master", "budget_section")

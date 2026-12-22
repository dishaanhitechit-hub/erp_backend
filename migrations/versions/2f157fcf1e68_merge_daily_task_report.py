"""merge daily task report into the main line

Joins the daily task report with the designation hierarchy, so ``flask db upgrade`` has a
single head again. No schema change.

Revision ID: 2f157fcf1e68
Revises: e2c7a9f4b1d6, a8aef5efd20a
"""

revision = "2f157fcf1e68"
down_revision = ("e2c7a9f4b1d6", "a8aef5efd20a")
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    pass

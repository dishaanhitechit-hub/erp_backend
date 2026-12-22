"""merge org structure and designation hierarchy

Joins the two branches that both started from c3f8b1d7e5a2, so ``flask db upgrade``
has a single head again. No schema change.

Revision ID: e2c7a9f4b1d6
Revises: 5cfae9a2640f, b8d4e1f7a3c6
"""

revision = "e2c7a9f4b1d6"
down_revision = ("5cfae9a2640f", "b8d4e1f7a3c6")
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    pass

"""merge traceability indexes and item loans

Joins the two branches that both started from f4c2a8e6b1d3, so
``flask db upgrade`` has a single head again. No schema change.

Revision ID: c3f8b1d7e5a2
Revises: a7d3e9c41f60, a9e4c7f2d6b8
"""

revision = "c3f8b1d7e5a2"
down_revision = ("a7d3e9c41f60", "a9e4c7f2d6b8")
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    pass

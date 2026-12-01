"""merge heads: stock ledger / closing stock indexes + fund head shares & order

Two branches were added in parallel on top of d9f3b5a7c2e4:
  * 3c50ae4d4faa → 01cec073f4e3 → 51e5648c385e → 7b2e9d41c3a8 (closing stock, stock ledger indexes)
  * e1a7c3d5f9b2 (fund head shares, drag & drop order)
They touch different tables; this revision only joins them so `flask db upgrade` has one head.

Revision ID: f2b4d6e8a1c3
Revises: 7b2e9d41c3a8, e1a7c3d5f9b2
Create Date: 2026-12-01
"""

revision = "f2b4d6e8a1c3"
down_revision = ("7b2e9d41c3a8", "e1a7c3d5f9b2")
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    pass

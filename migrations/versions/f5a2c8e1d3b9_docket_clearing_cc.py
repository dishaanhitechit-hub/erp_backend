"""Docket Clearing CC (DCLR): Expense Dockets post Dr expense / Cr DCLR,
the bulk-docket journal posts Dr DCLR / Cr staff — expense counted once, from
the docket.

Creates cc_codes 'DCLR' (system code) if missing, under a Balance Sheet
liability group (prefers 'Current Liabilities'), category taken from a CC
already in that group. Idempotent.

Revision ID: f5a2c8e1d3b9
Revises: e3c9f1a7b5d4
Create Date: 2026-11-30 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

revision = 'f5a2c8e1d3b9'
down_revision = 'e3c9f1a7b5d4'
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    if conn.execute(sa.text("SELECT 1 FROM cc_codes WHERE cc_code = 'DCLR'")).fetchone():
        conn.execute(sa.text("UPDATE cc_codes SET is_system = TRUE WHERE cc_code = 'DCLR'"))
        return

    group = None
    for pattern in ('%current liab%', '%liabilit%', '%payable%', '%creditor%'):
        group = conn.execute(sa.text(
            "SELECT id FROM group_master WHERE head_under = 'Balance Sheet' AND group_name ILIKE :p "
            "ORDER BY id LIMIT 1"), {"p": pattern}).fetchone()
        if group:
            break
    if not group:
        group = conn.execute(sa.text(
            "SELECT id FROM group_master WHERE head_under = 'Balance Sheet' ORDER BY id LIMIT 1")).fetchone()
    if not group:
        print("DCLR not created: no Balance Sheet group in group_master — create the CC by hand")
        return

    cat = conn.execute(sa.text(
        "SELECT category_code FROM cc_codes WHERE group_id = :g GROUP BY category_code "
        "ORDER BY count(*) DESC LIMIT 1"), {"g": group[0]}).fetchone() \
        or conn.execute(sa.text("SELECT fixed_code FROM category_master ORDER BY 1 LIMIT 1")).fetchone()
    if not cat:
        print("DCLR not created: no category in category_master — create the CC by hand")
        return

    conn.execute(sa.text(
        """INSERT INTO cc_codes (cc_code, cc_name, group_id, category_code, is_system, pl_linked, status,
                                 created_at, updated_at)
           VALUES ('DCLR', 'Docket Clearing (petty cash awaiting reimbursement)', :g, :c, TRUE, FALSE,
                   'Active', now(), now())"""), {"g": group[0], "c": cat[0]})


def downgrade():
    # kept: ledger lines may reference it
    pass

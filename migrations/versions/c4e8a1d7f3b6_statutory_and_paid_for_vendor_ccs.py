"""two CCs for journals on a purchase invoice

They were reasons of the debit note, but they are accounts:
  STDP  Statutory Deduction             PF, ESI, labour cess held from the vendor (TDS has TDSP)
  PMBP  Payment Made on Behalf of Party  paid by us for the vendor, to be taken from his invoice

A code that is already there keeps its name and group; only an empty 'Journal Adjust' is filled.

Revision ID: c4e8a1d7f3b6
Revises: a7c3e9f1b5d2
Create Date: 2027-01-01 15:30:00
"""
from alembic import op
import sqlalchemy as sa

revision = 'c4e8a1d7f3b6'
down_revision = 'a7c3e9f1b5d2'
branch_labels = None
depends_on = None

# code, name, balance sheet group, sub group, CC whose category it shares
CCS = (
    ("STDP", "Statutory Deduction", "Liabilities", "Duties & Taxes Payable", "TDSP"),
    ("PMBP", "Payment Made on Behalf of Party", "Asset", "Other Current Assets", "ARTH"),
)


def add_ccs(conn):
    def one(sql, **values):
        return conn.execute(sa.text(sql), values).scalar()

    for code, name, group_name, sub_name, like in CCS:
        if one("SELECT id FROM cc_codes WHERE UPPER(cc_code) = :c", c=code):
            conn.execute(sa.text("UPDATE cc_codes SET adjust_with = 'purchase' WHERE UPPER(cc_code) = :c AND adjust_with IS NULL"), {"c": code})
            continue
        group = one("SELECT MIN(id) FROM group_master WHERE group_name = :g", g=group_name)
        category = (one("SELECT category_code FROM cc_codes WHERE cc_code = :c", c=like)
                    or one("SELECT MIN(fixed_code) FROM category_master WHERE category_name = 'Others'"))
        if not group or not category:
            continue                       # other masters than expected: add it by hand in CC Master
        sub = one("SELECT MIN(id) FROM sub_group_master WHERE group_id = :g AND sub_group_name = :s", g=group, s=sub_name)
        conn.execute(sa.text(
            "INSERT INTO cc_codes (cc_code, cc_name, group_id, sub_group_id, category_code, is_non_ledger, is_system, "
            "pl_linked, adjust_with, status, created_at, updated_at) "
            "VALUES (:c, :n, :g, :s, :k, :no, :no, :no, 'purchase', 'Active', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"),
            {"c": code, "n": name, "g": group, "s": sub, "k": category, "no": False})


def upgrade():
    add_ccs(op.get_bind())


def downgrade():
    pass                                   # the CCs may be in use

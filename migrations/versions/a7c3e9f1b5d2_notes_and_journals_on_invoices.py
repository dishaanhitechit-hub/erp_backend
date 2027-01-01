"""debit / credit notes and journals against invoices

* debit_note_master.purchase_bill_id — a debit note is made on a purchase invoice (was: on a BRR)
* debit_note_items / credit_note_items: reason_code + reason (DN-01 Material Shortage …). cc_code is the
  account in CC master the amount goes back to; DN-… / CN-… codes stood there and could never be posted
* adjust_with on group_master, sub_group_master and cc_codes — 'sales' | 'purchase' | 'both' | 'none': offered
  first when a journal adjusts an invoice (master/journal_adjust.py), so a CC added later needs no program change
* the CCs of "Journal Adjust with Sales / Service" that are missing in CC master

Revision ID: a7c3e9f1b5d2
Revises: f2c6a8e4b0d9
Create Date: 2027-01-01 10:00:00
"""
from alembic import op
import sqlalchemy as sa

revision = 'a7c3e9f1b5d2'
down_revision = 'f2c6a8e4b0d9'
branch_labels = None
depends_on = None

ADJUST_TABLES = ("cc_codes", "sub_group_master", "group_master")
NOTES = (("debit_note_items", "DN-%"), ("credit_note_items", "CN-%"))

# code, name, adjust_with, balance sheet (group, sub group), profit & loss (group, sub group)
ADJUST_CCS = (
    ("TDSC", "TDS on Sale", "sales", ("Asset", "TDS Receivable"), None),
    ("RTND", "Retention / Security Deposit", "sales", ("Asset", "Retention / Security Receivable"), None),
    ("ARTH", "Vendor Payment by Customer", "sales", ("Asset", "Other Current Assets"), None),
    ("AHFR", "Amount Hold for Reason", "sales", ("Asset", "Retention / Security Receivable"), None),
    ("ADFR", "Amount Debited for Reason", "sales", ("Asset", "Trade Receivables"),
     ("Indirect Expenses", "Project /Site Expenses")),
    ("TDSP", "TDS on Service", "purchase", ("Liabilities", "Duties & Taxes Payable"), None),
    ("PHFR", "Payment Hold for Reason", "purchase", ("Liabilities", "Retention Payable"), None),
)


def _ids(conn, place):
    """(group id, sub group id or None) of the names; (None, None) when the group is not there."""
    if not place:
        return None, None
    group = conn.execute(sa.text("SELECT id FROM group_master WHERE group_name = :g ORDER BY id"),
                         {"g": place[0]}).scalar()
    sub = conn.execute(sa.text("SELECT id FROM sub_group_master WHERE group_id = :g AND sub_group_name = :s ORDER BY id"),
                       {"g": group, "s": place[1]}).scalar() if group else None
    return group, sub


def seed_adjust_ccs(conn):
    """Flag the adjustment CCs and add the missing ones. A CC that is already there keeps its place,
    except TDSC: tax the client deducted is ours to claim, not a liability (moved only while unused)."""
    category = conn.execute(sa.text("SELECT category_code FROM cc_codes WHERE cc_code = 'RTND'")).scalar()
    category = category or conn.execute(sa.text("SELECT MIN(fixed_code) FROM category_master WHERE category_name = 'Others'")).scalar()
    for code, name, use, bs, pl in ADJUST_CCS:
        group, sub = _ids(conn, bs)
        cc = conn.execute(sa.text("SELECT id, group_id FROM cc_codes WHERE cc_code = :c"), {"c": code}).first()
        if cc:
            conn.execute(sa.text("UPDATE cc_codes SET adjust_with = :u WHERE id = :i"), {"u": use, "i": cc.id})
            used = conn.execute(sa.text("SELECT COUNT(*) FROM accounting_ledger_lines WHERE cc_id = :i"), {"i": cc.id}).scalar()
            if code == "TDSC" and group and cc.group_id != group and not used:
                conn.execute(sa.text("UPDATE cc_codes SET group_id = :g, sub_group_id = :s WHERE id = :i"),
                             {"g": group, "s": sub, "i": cc.id})
            continue
        pl_group, pl_sub = _ids(conn, pl)
        if not group or not category or (pl and not pl_group):
            continue                       # other masters than expected: add it by hand in CC Master
        conn.execute(sa.text(
            "INSERT INTO cc_codes (cc_code, cc_name, group_id, sub_group_id, category_code, is_non_ledger, is_system, "
            "pl_linked, pl_group_id, pl_sub_group_id, adjust_with, status, created_at, updated_at) "
            "VALUES (:c, :n, :g, :s, :k, :no, :no, :p, :pg, :ps, :u, 'Active', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"),
            {"c": code, "n": name, "g": group, "s": sub, "k": category, "no": False, "p": bool(pl),
             "pg": pl_group, "ps": pl_sub, "u": use})


def move_reasons(conn):
    for table, like in NOTES:
        conn.execute(sa.text(f"UPDATE {table} SET reason_code = cc_code, reason = cc_name, cc_code = NULL, cc_name = NULL "
                             "WHERE cc_code LIKE :l"), {"l": like})


def link_debit_notes(conn):
    """Old notes name a BRR: its first approved tax invoice."""
    conn.execute(sa.text(
        "UPDATE debit_note_master SET purchase_bill_id = (SELECT MIN(p.id) FROM purchase_bill_master p "
        "WHERE p.brr_id = debit_note_master.brr_id AND p.workflow_status = 'Approved' "
        "AND LOWER(p.mode) NOT LIKE '%proforma%') WHERE brr_id IS NOT NULL AND purchase_bill_id IS NULL"))


def upgrade():
    op.add_column("debit_note_master", sa.Column("purchase_bill_id", sa.Integer(), nullable=True))
    op.create_foreign_key("fk_debit_note_purchase_bill", "debit_note_master", "purchase_bill_master",
                          ["purchase_bill_id"], ["id"])
    op.create_index("ix_debit_note_purchase_bill_id", "debit_note_master", ["purchase_bill_id"])
    op.create_index("ix_credit_note_sale_bill_id", "credit_note_master", ["sale_bill_id"])
    op.create_index("ix_journal_ref_bill", "journal_entry_master", ["ref_bill_type", "ref_bill_id"])
    for table, _ in NOTES:
        op.add_column(table, sa.Column("reason_code", sa.String(20), nullable=True))
        op.add_column(table, sa.Column("reason", sa.String(200), nullable=True))
    for table in ADJUST_TABLES:
        op.add_column(table, sa.Column("adjust_with", sa.String(10), nullable=True))
    conn = op.get_bind()
    move_reasons(conn)
    link_debit_notes(conn)
    seed_adjust_ccs(conn)


def downgrade():
    conn = op.get_bind()
    for table, _ in NOTES:
        conn.execute(sa.text(f"UPDATE {table} SET cc_code = reason_code, cc_name = reason WHERE reason_code IS NOT NULL"))
        op.drop_column(table, "reason")
        op.drop_column(table, "reason_code")
    for table in ADJUST_TABLES:
        op.drop_column(table, "adjust_with")           # the added CCs stay: they may be in use
    op.drop_index("ix_journal_ref_bill", table_name="journal_entry_master")
    op.drop_index("ix_credit_note_sale_bill_id", table_name="credit_note_master")
    op.drop_index("ix_debit_note_purchase_bill_id", table_name="debit_note_master")
    op.drop_constraint("fk_debit_note_purchase_bill", "debit_note_master", type_="foreignkey")
    op.drop_column("debit_note_master", "purchase_bill_id")

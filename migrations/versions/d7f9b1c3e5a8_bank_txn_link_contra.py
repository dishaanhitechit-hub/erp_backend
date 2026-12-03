"""bank statement lines can be mapped to contra entries (bank↔bank, bank↔cash transfers)

Revision ID: d7f9b1c3e5a8
Revises: c6e8a1b3d5f7
Create Date: 2026-12-03
"""
from alembic import op
import sqlalchemy as sa

revision = "d7f9b1c3e5a8"
down_revision = "c6e8a1b3d5f7"
branch_labels = None
depends_on = None

_OLD = ("(CASE WHEN docket_id IS NULL THEN 0 ELSE 1 END + CASE WHEN receipt_id IS NULL THEN 0 ELSE 1 END"
        " + CASE WHEN payment_id IS NULL THEN 0 ELSE 1 END) = 1")
_NEW = ("(CASE WHEN docket_id IS NULL THEN 0 ELSE 1 END + CASE WHEN receipt_id IS NULL THEN 0 ELSE 1 END"
        " + CASE WHEN payment_id IS NULL THEN 0 ELSE 1 END + CASE WHEN contra_id IS NULL THEN 0 ELSE 1 END) = 1")


def upgrade():
    op.add_column("bank_transaction_link", sa.Column("contra_id", sa.Integer(), nullable=True))
    op.create_foreign_key("fk_bank_txn_link_contra", "bank_transaction_link", "contra_entry_master",
                          ["contra_id"], ["id"], ondelete="CASCADE")
    op.create_index("ix_bank_transaction_link_contra_id", "bank_transaction_link", ["contra_id"])
    op.create_unique_constraint("uq_bank_txn_link_contra", "bank_transaction_link", ["transaction_id", "contra_id"])
    op.drop_constraint("ck_bank_txn_link_one_doc", "bank_transaction_link", type_="check")
    op.create_check_constraint("ck_bank_txn_link_one_doc", "bank_transaction_link", _NEW)


def downgrade():
    op.execute("DELETE FROM bank_transaction_link WHERE contra_id IS NOT NULL")
    op.drop_constraint("ck_bank_txn_link_one_doc", "bank_transaction_link", type_="check")
    op.create_check_constraint("ck_bank_txn_link_one_doc", "bank_transaction_link", _OLD)
    op.drop_constraint("uq_bank_txn_link_contra", "bank_transaction_link", type_="unique")
    op.drop_index("ix_bank_transaction_link_contra_id", "bank_transaction_link")
    op.drop_constraint("fk_bank_txn_link_contra", "bank_transaction_link", type_="foreignkey")
    op.drop_column("bank_transaction_link", "contra_id")

"""one bank statement line maps to many documents (split by amount)

* new table bank_transaction_link — one row per mapped document with its amount
  (docket / receipt / payment; each document maps to one line at most)
* the one-to-one columns linked_docket_id / linked_receipt_id / linked_payment_id
  are copied into it and dropped
* a mapping is reconciled when saved; reconciliation_status follows the mapped
  total: Unreconciled → Partly reconciled → Reconciled

Revision ID: d9f3b5a7c2e4
Revises: c8e2a4f6b1d3
Create Date: 2026-11-30
"""
from alembic import op
import sqlalchemy as sa


revision = "d9f3b5a7c2e4"
down_revision = "c8e2a4f6b1d3"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "bank_transaction_link",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("transaction_id", sa.Integer(),
                  sa.ForeignKey("bank_transaction.id", ondelete="CASCADE"), nullable=False),
        sa.Column("docket_id", sa.Integer(),
                  sa.ForeignKey("petty_cash_docket_voucher.id", ondelete="CASCADE"), nullable=True),
        sa.Column("receipt_id", sa.Integer(),
                  sa.ForeignKey("sale_receipt_master.id", ondelete="CASCADE"), nullable=True),
        sa.Column("payment_id", sa.Integer(),
                  sa.ForeignKey("bill_payment_receipt_master.id", ondelete="CASCADE"), nullable=True),
        sa.Column("amount", sa.Numeric(15, 2), nullable=False),
        sa.Column("linked_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("linked_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("docket_id", name="uq_bank_txn_link_docket"),
        sa.UniqueConstraint("receipt_id", name="uq_bank_txn_link_receipt"),
        sa.UniqueConstraint("payment_id", name="uq_bank_txn_link_payment"),
        sa.CheckConstraint(
            "(CASE WHEN docket_id IS NULL THEN 0 ELSE 1 END + CASE WHEN receipt_id IS NULL THEN 0 ELSE 1 END"
            " + CASE WHEN payment_id IS NULL THEN 0 ELSE 1 END) = 1",
            name="ck_bank_txn_link_one_doc"),
        sa.CheckConstraint("amount > 0", name="ck_bank_txn_link_amount"),
    )
    op.create_index("ix_bank_transaction_link_transaction_id", "bank_transaction_link", ["transaction_id"])

    # old one-to-one links → link rows. The document had to equal the line, so amount = the line.
    for col in ("linked_docket_id", "linked_receipt_id", "linked_payment_id"):
        target = col.replace("linked_", "")
        op.execute(f"""
            INSERT INTO bank_transaction_link (transaction_id, {target}, amount, linked_by, linked_at)
            SELECT id, {col}, COALESCE(debit_amount, 0) + COALESCE(credit_amount, 0), linked_by, COALESCE(linked_at, NOW())
              FROM bank_transaction
             WHERE {col} IS NOT NULL AND COALESCE(debit_amount, 0) + COALESCE(credit_amount, 0) > 0
        """)
    # every mapped line was fully used → Reconciled (old "reserved" lines too: mapping = reconciled now)
    op.execute("""
        UPDATE bank_transaction t
           SET reconciliation_status = 'Reconciled',
               reconciled_at = COALESCE(t.reconciled_at, t.linked_at, NOW()),
               reconciled_by = COALESCE(t.reconciled_by, t.linked_by)
         WHERE EXISTS (SELECT 1 FROM bank_transaction_link l WHERE l.transaction_id = t.id)
    """)
    with op.batch_alter_table("bank_transaction") as b:
        b.drop_column("linked_payment_id")
        b.drop_column("linked_receipt_id")
        b.drop_column("linked_docket_id")


def downgrade():
    with op.batch_alter_table("bank_transaction") as b:
        b.add_column(sa.Column("linked_docket_id", sa.Integer(), nullable=True))
        b.add_column(sa.Column("linked_receipt_id", sa.Integer(), nullable=True))
        b.add_column(sa.Column("linked_payment_id", sa.Integer(), nullable=True))
        b.create_foreign_key("bank_transaction_linked_docket_id_fkey", "petty_cash_docket_voucher",
                             ["linked_docket_id"], ["id"], ondelete="SET NULL")
        b.create_foreign_key("fk_bank_txn_receipt", "sale_receipt_master",
                             ["linked_receipt_id"], ["id"], ondelete="SET NULL")
        b.create_foreign_key("fk_bank_txn_payment", "bill_payment_receipt_master",
                             ["linked_payment_id"], ["id"], ondelete="SET NULL")
        b.create_unique_constraint("bank_transaction_linked_docket_id_key", ["linked_docket_id"])
        b.create_unique_constraint("uq_bank_txn_receipt", ["linked_receipt_id"])
        b.create_unique_constraint("uq_bank_txn_payment", ["linked_payment_id"])
    # the old columns hold one document per line: keep the first mapping of each line
    op.execute("""
        UPDATE bank_transaction t
           SET linked_docket_id = l.docket_id, linked_receipt_id = l.receipt_id, linked_payment_id = l.payment_id
          FROM (SELECT DISTINCT ON (transaction_id) transaction_id, docket_id, receipt_id, payment_id
                  FROM bank_transaction_link ORDER BY transaction_id, id) l
         WHERE l.transaction_id = t.id
    """)
    op.execute("""
        UPDATE bank_transaction SET reconciliation_status = 'Unreconciled'
         WHERE reconciliation_status = 'Partly reconciled'
    """)
    op.drop_index("ix_bank_transaction_link_transaction_id", table_name="bank_transaction_link")
    op.drop_table("bank_transaction_link")

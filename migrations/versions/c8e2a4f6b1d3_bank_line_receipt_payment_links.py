"""bank statement lines link to sale receipts (CR) and bill payments (DR)

Revision ID: c8e2a4f6b1d3
Revises: b6dd5d8260a8
Create Date: 2026-11-30
"""
from alembic import op
import sqlalchemy as sa


revision = "c8e2a4f6b1d3"
down_revision = "b6dd5d8260a8"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("bank_transaction") as b:
        b.add_column(sa.Column("linked_receipt_id", sa.Integer(), nullable=True))
        b.add_column(sa.Column("linked_payment_id", sa.Integer(), nullable=True))
        b.create_foreign_key("fk_bank_txn_receipt", "sale_receipt_master",
                             ["linked_receipt_id"], ["id"], ondelete="SET NULL")
        b.create_foreign_key("fk_bank_txn_payment", "bill_payment_receipt_master",
                             ["linked_payment_id"], ["id"], ondelete="SET NULL")
        b.create_unique_constraint("uq_bank_txn_receipt", ["linked_receipt_id"])
        b.create_unique_constraint("uq_bank_txn_payment", ["linked_payment_id"])

    with op.batch_alter_table("bank_transaction_log") as b:
        b.add_column(sa.Column("doc_type", sa.String(20), nullable=True))
        b.alter_column("docket_no", existing_type=sa.String(30), type_=sa.String(50), existing_nullable=True)


def downgrade():
    with op.batch_alter_table("bank_transaction_log") as b:
        b.alter_column("docket_no", existing_type=sa.String(50), type_=sa.String(30), existing_nullable=True)
        b.drop_column("doc_type")

    with op.batch_alter_table("bank_transaction") as b:
        b.drop_constraint("uq_bank_txn_payment", type_="unique")
        b.drop_constraint("uq_bank_txn_receipt", type_="unique")
        b.drop_constraint("fk_bank_txn_payment", type_="foreignkey")
        b.drop_constraint("fk_bank_txn_receipt", type_="foreignkey")
        b.drop_column("linked_payment_id")
        b.drop_column("linked_receipt_id")

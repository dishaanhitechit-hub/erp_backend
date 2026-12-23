"""fund heads by project: inter-project loans, automatic repayment, percentage split

Revision ID: c8e1a3b5d7f9
Revises: b7d21f4e90a3
Create Date: 2026-12-23
"""
from alembic import op
import sqlalchemy as sa


revision = "c8e1a3b5d7f9"
down_revision = "b7d21f4e90a3"
branch_labels = None
depends_on = None


def upgrade():
    # a transfer now has a project on each side: project_code = money OUT, to_project_code = money IN
    op.add_column("fund_head_transfers", sa.Column("to_project_code", sa.String(50),
                                                   sa.ForeignKey("projects.project_code"), nullable=True))
    op.execute("UPDATE fund_head_transfers SET to_project_code = project_code")
    op.alter_column("fund_head_transfers", "to_project_code", nullable=False)
    op.add_column("fund_head_transfers", sa.Column("auto_receipt_id", sa.Integer(), nullable=True))
    op.create_index("ix_fund_head_transfers_auto_receipt_id", "fund_head_transfers", ["auto_receipt_id"])
    op.drop_constraint("ck_fund_transfer_two_heads", "fund_head_transfers", type_="check")
    op.create_check_constraint("ck_fund_transfer_two_heads", "fund_head_transfers",
                               "from_head_id <> to_head_id OR project_code <> to_project_code")

    op.add_column("fund_head_allocations", sa.Column("is_loan_repayment", sa.Boolean(), nullable=False,
                                                     server_default=sa.text("false")))
    op.create_index("ix_fund_entry_head_project", "fund_head_entries", ["head_id", "project_code"])

    op.create_table(
        "fund_head_percents",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_code", sa.String(50), sa.ForeignKey("projects.project_code"), nullable=False),
        sa.Column("bank_cash_id", sa.Integer(), sa.ForeignKey("bank_cash.id", ondelete="CASCADE"), nullable=False),
        sa.Column("head_id", sa.Integer(), sa.ForeignKey("fund_heads.id"), nullable=False),
        sa.Column("percent", sa.Numeric(7, 4), nullable=False),
        sa.Column("sl_no", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("updated_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("project_code", "bank_cash_id", "head_id", name="uq_fund_head_percent"),
        sa.CheckConstraint("percent > 0 AND percent <= 100", name="ck_fund_head_percent"),
    )


def downgrade():
    op.drop_table("fund_head_percents")
    op.drop_index("ix_fund_entry_head_project", "fund_head_entries")
    op.drop_column("fund_head_allocations", "is_loan_repayment")
    op.drop_constraint("ck_fund_transfer_two_heads", "fund_head_transfers", type_="check")
    # NOT VALID: loans between projects on the same head may exist by now
    op.execute("ALTER TABLE fund_head_transfers ADD CONSTRAINT ck_fund_transfer_two_heads "
               "CHECK (from_head_id <> to_head_id) NOT VALID")
    op.drop_index("ix_fund_head_transfers_auto_receipt_id", "fund_head_transfers")
    op.drop_column("fund_head_transfers", "auto_receipt_id")
    op.drop_column("fund_head_transfers", "to_project_code")

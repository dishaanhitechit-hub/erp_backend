"""Journal Entry: monthly recurring vouchers

  * journal_entry_master.is_recurring / recurring_day / recurring_end_date
    on the template voucher
  * recurring_source_id + recurring_period ("YYYY-MM") on each auto-created
    copy, unique together so a month is never created twice

Revision ID: c6e8a1b3d5f7
Revises: b4d6f8a2c1e3
Create Date: 2026-12-02
"""
from alembic import op
import sqlalchemy as sa

revision = "c6e8a1b3d5f7"
down_revision = "b4d6f8a2c1e3"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("journal_entry_master") as t:
        t.add_column(sa.Column("is_recurring", sa.Boolean(), nullable=False, server_default=sa.false()))
        t.add_column(sa.Column("recurring_day", sa.Integer(), nullable=True))
        t.add_column(sa.Column("recurring_end_date", sa.Date(), nullable=True))
        t.add_column(sa.Column("recurring_source_id", sa.Integer(), nullable=True))
        t.add_column(sa.Column("recurring_period", sa.String(7), nullable=True))
        t.create_foreign_key("fk_je_recurring_source", "journal_entry_master",
                             ["recurring_source_id"], ["id"], ondelete="SET NULL")
        t.create_index("ix_journal_entry_master_recurring_source_id", ["recurring_source_id"])
        t.create_unique_constraint("uq_je_recurring_source_period",
                                   ["recurring_source_id", "recurring_period"])


def downgrade():
    with op.batch_alter_table("journal_entry_master") as t:
        t.drop_constraint("uq_je_recurring_source_period", type_="unique")
        t.drop_index("ix_journal_entry_master_recurring_source_id")
        t.drop_constraint("fk_je_recurring_source", type_="foreignkey")
        t.drop_column("recurring_period")
        t.drop_column("recurring_source_id")
        t.drop_column("recurring_end_date")
        t.drop_column("recurring_day")
        t.drop_column("is_recurring")

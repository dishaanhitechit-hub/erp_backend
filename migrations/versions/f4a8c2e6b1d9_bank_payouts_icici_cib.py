"""bank payouts through ICICI Corporate API (CIB)

  * bank_payouts      one row per attempt to pay an approved Bill Payment through the bank API
  * bank_api_log      append-only audit of every bank API call (masked)
  * bank_cash         + cib_enabled, cib_workflow_reqd
  * vendors           + upi_id, bank_details_changed_at
  * bill_payment_receipt_master + payout_status
  * feature_pages 'bank_payout' (Bank Payouts page; EDIT = may release payments to the bank)

Revision ID: f4a8c2e6b1d9
Revises: e1b5d9c7a3f2
Create Date: 2026-12-04 16:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

revision = "f4a8c2e6b1d9"
down_revision = "e1b5d9c7a3f2"
branch_labels = None
depends_on = None

_SIBLINGS = ("payment", "bank_statement", "fund_head", "receipt", "contra", "journal")


def _submodule_id(conn):
    for code in _SIBLINGS:
        row = conn.execute(sa.text("SELECT submodule_id FROM feature_pages WHERE page_code = :c LIMIT 1"),
                           {"c": code}).fetchone()
        if row:
            return row[0]
    main = conn.execute(sa.text(
        "SELECT id FROM main_modules WHERE module_name = 'Finance Management' LIMIT 1")).fetchone()
    if not main:
        main = conn.execute(sa.text(
            "INSERT INTO main_modules (module_name, icon) VALUES ('Finance Management', 'Wallet') RETURNING id")).fetchone()
    sub = conn.execute(sa.text(
        "SELECT id FROM sub_modules WHERE main_module_id = :m AND submodule_name = 'Accounts' LIMIT 1"),
        {"m": main[0]}).fetchone()
    if not sub:
        sub = conn.execute(sa.text(
            "INSERT INTO sub_modules (main_module_id, submodule_name) VALUES (:m, 'Accounts') RETURNING id"),
            {"m": main[0]}).fetchone()
    return sub[0]


def upgrade():
    op.add_column("bank_cash", sa.Column("cib_enabled", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("bank_cash", sa.Column("cib_workflow_reqd", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.add_column("vendors", sa.Column("upi_id", sa.String(100), nullable=True))
    op.add_column("vendors", sa.Column("bank_details_changed_at", sa.DateTime(), nullable=True))
    op.add_column("bill_payment_receipt_master", sa.Column("payout_status", sa.String(30), nullable=True))

    op.create_table(
        "bank_payouts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("payout_uuid", sa.String(36), nullable=False, unique=True),
        sa.Column("bill_payment_id", sa.Integer(), sa.ForeignKey("bill_payment_receipt_master.id"), nullable=False),
        sa.Column("attempt_no", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("project_code", sa.String(50), nullable=True),
        sa.Column("environment", sa.String(10), nullable=False),
        sa.Column("bank", sa.String(20), nullable=False, server_default="ICICI"),
        sa.Column("unique_id", sa.String(40), nullable=True, unique=True),
        sa.Column("debit_bank_ac_id", sa.Integer(), sa.ForeignKey("bank_cash.id"), nullable=False),
        sa.Column("txn_type", sa.String(5), nullable=False),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("vendor_id", sa.Integer(), sa.ForeignKey("vendors.id"), nullable=True),
        sa.Column("payee_name", sa.String(80), nullable=False),
        sa.Column("payee_account", sa.String(40), nullable=True),
        sa.Column("payee_ifsc", sa.String(20), nullable=True),
        sa.Column("payee_upi_id", sa.String(100), nullable=True),
        sa.Column("remarks", sa.String(255), nullable=True),
        sa.Column("workflow_reqd", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("status", sa.String(30), nullable=False, server_default="SENDING"),
        sa.Column("bank_status", sa.String(120), nullable=True),
        sa.Column("req_id", sa.String(40), nullable=True),
        sa.Column("utr", sa.String(40), nullable=True),
        sa.Column("error_code", sa.String(40), nullable=True),
        sa.Column("message", sa.String(500), nullable=True),
        sa.Column("neft_status", sa.String(120), nullable=True),
        sa.Column("credit_date", sa.String(40), nullable=True),
        sa.Column("needs_attention", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("attention_note", sa.String(500), nullable=True),
        sa.Column("released_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("released_at", sa.DateTime(), nullable=False),
        sa.Column("last_checked_at", sa.DateTime(), nullable=True),
        sa.Column("next_check_at", sa.DateTime(), nullable=True),
        sa.Column("check_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("bill_payment_id", "attempt_no", name="uq_bank_payout_attempt"),
    )
    op.create_index("ix_bank_payouts_bill_payment_id", "bank_payouts", ["bill_payment_id"])
    op.create_index("ix_bank_payouts_project_code", "bank_payouts", ["project_code"])
    op.create_index("ix_bank_payouts_status", "bank_payouts", ["status"])
    op.create_index("ix_bank_payouts_utr", "bank_payouts", ["utr"])
    op.create_index("ix_bank_payouts_next_check_at", "bank_payouts", ["next_check_at"])
    op.create_index("uq_bank_payout_active", "bank_payouts", ["bill_payment_id"], unique=True,
                    postgresql_where=sa.text("status NOT IN ('FAILED', 'RETURNED')"))

    op.create_table(
        "bank_api_log",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("payout_id", sa.Integer(), sa.ForeignKey("bank_payouts.id"), nullable=True),
        sa.Column("bank_cash_id", sa.Integer(), sa.ForeignKey("bank_cash.id"), nullable=True),
        sa.Column("api", sa.String(40), nullable=False),
        sa.Column("environment", sa.String(10), nullable=False),
        sa.Column("outcome", sa.String(30), nullable=True),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("error", sa.String(500), nullable=True),
        sa.Column("request_data", sa.JSON(), nullable=True),
        sa.Column("response_data", sa.JSON(), nullable=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_bank_api_log_payout_id", "bank_api_log", ["payout_id"])
    op.create_index("ix_bank_api_log_created_at", "bank_api_log", ["created_at"])

    conn = op.get_bind()
    if not conn.execute(sa.text("SELECT 1 FROM feature_pages WHERE page_code = 'bank_payout'")).fetchone():
        conn.execute(sa.text(
            """INSERT INTO feature_pages (submodule_id, page_name, page_code, route_path, is_menu_visible, sort_order)
            VALUES (:sid, 'Bank Payouts', 'bank_payout', '/finance-management/account/bank-payouts', TRUE, 101)"""
        ), {"sid": _submodule_id(conn)})


def downgrade():
    op.drop_index("ix_bank_api_log_created_at", table_name="bank_api_log")
    op.drop_index("ix_bank_api_log_payout_id", table_name="bank_api_log")
    op.drop_table("bank_api_log")
    op.drop_index("uq_bank_payout_active", table_name="bank_payouts")
    for ix in ("next_check_at", "utr", "status", "project_code", "bill_payment_id"):
        op.drop_index(f"ix_bank_payouts_{ix}", table_name="bank_payouts")
    op.drop_table("bank_payouts")
    op.drop_column("bill_payment_receipt_master", "payout_status")
    op.drop_column("vendors", "bank_details_changed_at")
    op.drop_column("vendors", "upi_id")
    op.drop_column("bank_cash", "cib_workflow_reqd")
    op.drop_column("bank_cash", "cib_enabled")
    # feature page kept on purpose: permissions may reference it

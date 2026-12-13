"""asset management P2: inter-project loans, earmarks, loan returns, receipts, incidents

Additive only (ASSET_MANAGEMENT_PLAN.md §3, §10):
  * gin_master: to_project_code, expected_return_date
  * gin_items: is_asset, asset_code, asset_batch_id  (+ gin_item_units)
  * asset_ledger: loan_id
  * asset_loans, asset_loan_lines, asset_earmarks, asset_loan_returns(+lines),
    asset_receipts(+lines), asset_loan_incidents
  * feature pages am_asset_receipt / am_loan_return / am_loan_incident and
    approval modules am_loan_return / am_loan_incident

Revision ID: b8d4e2f6a1c3
Revises: a3f7c1e9b2d4
"""
import sqlalchemy as sa
from alembic import op

revision = "b8d4e2f6a1c3"
down_revision = "a3f7c1e9b2d4"
branch_labels = None
depends_on = None


def _tables():
    return set(sa.inspect(op.get_bind()).get_table_names())


def _cols(table):
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def _workflow_cols():
    return [
        sa.Column("workflow_status", sa.String(30), server_default="Draft"),
        sa.Column("status", sa.String(30), server_default="Active"),
        sa.Column("current_level", sa.Integer, server_default="0"),
        sa.Column("locked", sa.Boolean, server_default=sa.false()),
        sa.Column("created_by", sa.Integer, sa.ForeignKey("users.id")),
        sa.Column("updated_by", sa.Integer, sa.ForeignKey("users.id")),
        sa.Column("submitted_by", sa.Integer, sa.ForeignKey("users.id")),
        sa.Column("approved_by", sa.Integer, sa.ForeignKey("users.id")),
        sa.Column("rejected_by", sa.Integer, sa.ForeignKey("users.id")),
        sa.Column("created_at", sa.DateTime),
        sa.Column("updated_at", sa.DateTime),
        sa.Column("submitted_at", sa.DateTime),
        sa.Column("final_approved_at", sa.DateTime),
        sa.Column("rejected_at", sa.DateTime),
        sa.Column("correction_sent_at", sa.DateTime),
    ]


def upgrade():
    tables = _tables()

    # ── existing tables ────────────────────────────────────────────────────
    have = _cols("gin_master")
    if "to_project_code" not in have:
        op.add_column("gin_master", sa.Column("to_project_code", sa.String(50),
                                              sa.ForeignKey("projects.project_code"), nullable=True))
    if "expected_return_date" not in have:
        op.add_column("gin_master", sa.Column("expected_return_date", sa.Date, nullable=True))

    have = _cols("gin_items")
    if "is_asset" not in have:
        op.add_column("gin_items", sa.Column("is_asset", sa.Boolean, nullable=False, server_default=sa.false()))
    if "asset_code" not in have:
        op.add_column("gin_items", sa.Column("asset_code", sa.String(50), sa.ForeignKey("assets.asset_code"),
                                             nullable=True))
    if "asset_batch_id" not in have:
        op.add_column("gin_items", sa.Column("asset_batch_id", sa.Integer, sa.ForeignKey("asset_batches.id"),
                                             nullable=True))

    # ── loans ──────────────────────────────────────────────────────────────
    if "asset_loans" not in tables:
        op.create_table(
            "asset_loans",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("loan_no", sa.String(30), nullable=False, unique=True),
            sa.Column("gin_id", sa.Integer, sa.ForeignKey("gin_master.id"), nullable=False, index=True),
            sa.Column("lender_project_code", sa.String(50), sa.ForeignKey("projects.project_code"), nullable=False),
            sa.Column("borrower_project_code", sa.String(50), sa.ForeignKey("projects.project_code"),
                      nullable=False),
            sa.Column("issue_date", sa.Date, nullable=False),
            sa.Column("expected_return_date", sa.Date, nullable=True),
            sa.Column("status", sa.String(20), nullable=False, server_default="IN_TRANSIT"),
            sa.Column("remarks", sa.Text),
            sa.Column("created_by", sa.Integer, sa.ForeignKey("users.id")),
            sa.Column("created_at", sa.DateTime),
            sa.Column("updated_at", sa.DateTime),
            sa.CheckConstraint("lender_project_code <> borrower_project_code", name="ck_asset_loan_parties"),
        )
        op.create_index("ix_asset_loan_borrower", "asset_loans", ["borrower_project_code", "status"])
        op.create_index("ix_asset_loan_lender", "asset_loans", ["lender_project_code", "status"])
        op.execute("CREATE UNIQUE INDEX uq_asset_loan_gin_live ON asset_loans (gin_id) WHERE status <> 'CANCELLED'")

    if "loan_id" not in _cols("asset_ledger"):
        op.add_column("asset_ledger", sa.Column("loan_id", sa.Integer, sa.ForeignKey("asset_loans.id"),
                                                nullable=True))
        op.create_index("ix_asset_ledger_loan_id", "asset_ledger", ["loan_id"])

    if "asset_loan_lines" not in tables:
        q = lambda name: sa.Column(name, sa.Numeric(14, 3), nullable=False, server_default="0")  # noqa: E731
        op.create_table(
            "asset_loan_lines",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("loan_id", sa.Integer, sa.ForeignKey("asset_loans.id"), nullable=False, index=True),
            sa.Column("gin_item_id", sa.Integer, sa.ForeignKey("gin_items.id"), nullable=False),
            sa.Column("asset_code", sa.String(50), sa.ForeignKey("assets.asset_code"), nullable=False),
            sa.Column("batch_id", sa.Integer, sa.ForeignKey("asset_batches.id"), nullable=False),
            sa.Column("unit_id", sa.Integer, sa.ForeignKey("asset_units.id"), nullable=True),
            sa.Column("qty_issued", sa.Numeric(14, 3), nullable=False),
            q("qty_received"), q("qty_disputed"), q("qty_cancelled"), q("qty_transit_lost"),
            q("qty_returned"), q("qty_lost"),
            sa.CheckConstraint("qty_issued > 0", name="ck_asset_loan_line_issued"),
            sa.CheckConstraint("qty_received + qty_disputed + qty_cancelled + qty_transit_lost <= qty_issued",
                               name="ck_asset_loan_line_transit"),
            sa.CheckConstraint("qty_returned + qty_lost <= qty_received", name="ck_asset_loan_line_back"),
            sa.CheckConstraint("qty_received >= 0 AND qty_disputed >= 0 AND qty_cancelled >= 0 "
                               "AND qty_transit_lost >= 0 AND qty_returned >= 0 AND qty_lost >= 0",
                               name="ck_asset_loan_line_nonneg"),
        )

    if "asset_earmarks" not in tables:
        op.create_table(
            "asset_earmarks",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("loan_line_id", sa.Integer, sa.ForeignKey("asset_loan_lines.id"), nullable=False,
                      index=True),
            sa.Column("grn_item_id", sa.Integer, sa.ForeignKey("grn_items.id"), nullable=True),
            sa.Column("batch_id", sa.Integer, sa.ForeignKey("asset_batches.id"), nullable=False, index=True),
            sa.Column("unit_id", sa.Integer, sa.ForeignKey("asset_units.id"), nullable=True),
            sa.Column("qty", sa.Numeric(14, 3), nullable=False),
            sa.Column("status", sa.String(20), nullable=False, server_default="ACTIVE"),
            sa.Column("is_override", sa.Boolean, nullable=False, server_default=sa.false()),
            sa.Column("override_remark", sa.Text),
            sa.Column("created_by", sa.Integer, sa.ForeignKey("users.id")),
            sa.Column("created_at", sa.DateTime),
            sa.Column("released_at", sa.DateTime),
            sa.CheckConstraint("qty > 0", name="ck_asset_earmark_qty"),
        )
        op.execute("CREATE UNIQUE INDEX uq_asset_earmark_line ON asset_earmarks "
                   "(loan_line_id, grn_item_id, batch_id, coalesce(unit_id, 0)) WHERE status = 'ACTIVE'")

    if "asset_loan_returns" not in tables:
        op.create_table(
            "asset_loan_returns",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("return_no", sa.String(30), nullable=False, unique=True),
            sa.Column("return_uuid", sa.String(36), nullable=False, unique=True, index=True),
            sa.Column("loan_id", sa.Integer, sa.ForeignKey("asset_loans.id"), nullable=False, index=True),
            sa.Column("borrower_project_code", sa.String(50), sa.ForeignKey("projects.project_code"),
                      nullable=False, index=True),
            sa.Column("lender_project_code", sa.String(50), sa.ForeignKey("projects.project_code"),
                      nullable=False),
            sa.Column("source_grn_id", sa.Integer, sa.ForeignKey("grn_master.id"), nullable=True),
            sa.Column("return_date", sa.Date, nullable=False),
            sa.Column("remarks", sa.Text),
            *_workflow_cols(),
        )
        op.create_table(
            "asset_loan_return_lines",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("return_id", sa.Integer, sa.ForeignKey("asset_loan_returns.id", ondelete="CASCADE"),
                      nullable=False, index=True),
            sa.Column("loan_line_id", sa.Integer, sa.ForeignKey("asset_loan_lines.id"), nullable=False),
            sa.Column("mode", sa.String(12), nullable=False, server_default="ORIGINAL"),
            sa.Column("batch_id", sa.Integer, sa.ForeignKey("asset_batches.id"), nullable=False),
            sa.Column("unit_id", sa.Integer, sa.ForeignKey("asset_units.id"), nullable=True),
            sa.Column("earmark_id", sa.Integer, sa.ForeignKey("asset_earmarks.id"), nullable=True),
            sa.Column("damaged", sa.Boolean, nullable=False, server_default=sa.false()),
            sa.Column("qty", sa.Numeric(14, 3), nullable=False),
            sa.Column("qty_received", sa.Numeric(14, 3), nullable=False, server_default="0"),
            sa.Column("remarks", sa.Text),
            sa.CheckConstraint("qty > 0", name="ck_asset_return_line_qty"),
            sa.CheckConstraint("qty_received >= 0 AND qty_received <= qty", name="ck_asset_return_line_received"),
            sa.CheckConstraint("mode IN ('ORIGINAL', 'EQUIVALENT')", name="ck_asset_return_line_mode"),
        )

    if "asset_receipts" not in tables:
        op.create_table(
            "asset_receipts",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("receipt_no", sa.String(30), nullable=False, unique=True),
            sa.Column("kind", sa.String(20), nullable=False),
            sa.Column("gin_id", sa.Integer, sa.ForeignKey("gin_master.id"), nullable=True, index=True),
            sa.Column("return_id", sa.Integer, sa.ForeignKey("asset_loan_returns.id"), nullable=True, index=True),
            sa.Column("loan_id", sa.Integer, sa.ForeignKey("asset_loans.id"), nullable=True, index=True),
            sa.Column("project_code", sa.String(50), sa.ForeignKey("projects.project_code"), nullable=False),
            sa.Column("receipt_date", sa.Date, nullable=False),
            sa.Column("remarks", sa.Text),
            sa.Column("is_reversed", sa.Boolean, nullable=False, server_default=sa.false()),
            sa.Column("confirmed_by", sa.Integer, sa.ForeignKey("users.id")),
            sa.Column("created_at", sa.DateTime),
        )
        op.create_table(
            "asset_receipt_lines",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("receipt_id", sa.Integer, sa.ForeignKey("asset_receipts.id", ondelete="CASCADE"),
                      nullable=False, index=True),
            sa.Column("loan_line_id", sa.Integer, sa.ForeignKey("asset_loan_lines.id"), nullable=True),
            sa.Column("return_line_id", sa.Integer, sa.ForeignKey("asset_loan_return_lines.id"), nullable=True),
            sa.Column("qty_received", sa.Numeric(14, 3), nullable=False, server_default="0"),
            sa.Column("qty_short", sa.Numeric(14, 3), nullable=False, server_default="0"),
            sa.Column("unit_ids", sa.JSON),
            sa.Column("remark", sa.Text),
        )

    if "asset_loan_incidents" not in tables:
        op.create_table(
            "asset_loan_incidents",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("incident_no", sa.String(30), nullable=False, unique=True),
            sa.Column("incident_uuid", sa.String(36), nullable=False, unique=True, index=True),
            sa.Column("loan_id", sa.Integer, sa.ForeignKey("asset_loans.id"), nullable=False, index=True),
            sa.Column("loan_line_id", sa.Integer, sa.ForeignKey("asset_loan_lines.id"), nullable=False),
            sa.Column("borrower_project_code", sa.String(50), sa.ForeignKey("projects.project_code"),
                      nullable=False, index=True),
            sa.Column("lender_project_code", sa.String(50), sa.ForeignKey("projects.project_code"),
                      nullable=False, index=True),
            sa.Column("unit_id", sa.Integer, sa.ForeignKey("asset_units.id"), nullable=True),
            sa.Column("kind", sa.String(10), nullable=False),
            sa.Column("resolution", sa.String(20), nullable=False),
            sa.Column("qty", sa.Numeric(14, 3), nullable=False),
            sa.Column("incident_date", sa.Date, nullable=False),
            sa.Column("remarks", sa.Text),
            *_workflow_cols(),
            sa.CheckConstraint("qty > 0", name="ck_asset_incident_qty"),
            sa.CheckConstraint("kind IN ('DAMAGED', 'LOST')", name="ck_asset_incident_kind"),
            sa.CheckConstraint(
                "(kind = 'DAMAGED' AND resolution = 'RETURN_DAMAGED') OR "
                "(kind = 'LOST' AND resolution IN ('WRITE_OFF', 'REPLACE'))",
                name="ck_asset_incident_resolution"),
        )

    if "gin_item_units" not in tables:
        op.create_table(
            "gin_item_units",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("gin_item_id", sa.Integer, sa.ForeignKey("gin_items.id", ondelete="CASCADE"),
                      nullable=False, index=True),
            sa.Column("unit_id", sa.Integer, sa.ForeignKey("asset_units.id"), nullable=False),
            sa.UniqueConstraint("gin_item_id", "unit_id", name="uq_gin_item_unit"),
        )

    # ── pages + approval modules (next to am_asset_register, like P1) ──────
    conn = op.get_bind()
    for name, code, path, order in (
        ("Asset Loans", "am_asset_receipt", "/asset-management/loans", 3),
        ("Loan Returns", "am_loan_return", "/asset-management/loan-returns", 4),
        ("Loan Incidents", "am_loan_incident", "/asset-management/loan-incidents", 5),
    ):
        conn.execute(sa.text("""
            INSERT INTO feature_pages (submodule_id, page_name, page_code, route_path, is_menu_visible, sort_order)
            SELECT fp.submodule_id, :name, :code, :path, TRUE, COALESCE(fp.sort_order, 0) + :ord
            FROM feature_pages fp
            WHERE fp.page_code = 'am_asset_register'
              AND NOT EXISTS (SELECT 1 FROM feature_pages WHERE page_code = :code)
            LIMIT 1"""), {"name": name, "code": code, "path": path, "ord": order})
    for code, name in (("am_loan_return", "Loan Return"), ("am_loan_incident", "Loan Incident")):
        conn.execute(sa.text("""
            INSERT INTO module_master (module_code, module_name, status)
            SELECT :code, :name, 'Active'
            WHERE NOT EXISTS (SELECT 1 FROM module_master WHERE module_code = :code)"""),
                     {"code": code, "name": name})


def downgrade():
    tables = _tables()
    for t in ("gin_item_units", "asset_loan_incidents", "asset_receipt_lines", "asset_receipts",
              "asset_loan_return_lines", "asset_loan_returns", "asset_earmarks"):
        if t in tables:
            op.drop_table(t)
    if "loan_id" in _cols("asset_ledger"):
        op.drop_index("ix_asset_ledger_loan_id", table_name="asset_ledger")
        op.drop_column("asset_ledger", "loan_id")
    for t in ("asset_loan_lines", "asset_loans"):
        if t in tables:
            op.drop_table(t)
    have = _cols("gin_items")
    for c in ("asset_batch_id", "asset_code", "is_asset"):
        if c in have:
            op.drop_column("gin_items", c)
    have = _cols("gin_master")
    for c in ("expected_return_date", "to_project_code"):
        if c in have:
            op.drop_column("gin_master", c)

"""asset management P1: tracking config on assets, batches, units, positions, ledger, opening registration

Additive only (see ASSET_MANAGEMENT_PLAN.md §3, §10):
  * assets: tracking_mode (default BATCH), unit_prefix, serial_required
  * new tables asset_batches, asset_units, asset_positions, asset_ledger,
    asset_opening_registrations, asset_opening_lines
  * data: permission pages am_opening_registration / am_tag_units next to
    am_asset_register (when that page exists) and module_master rows so the
    approval path can be set for am_opening_registration. Kept on downgrade.

Revision ID: a3f7c1e9b2d4
Revises: d7b3f9a2c5e8
Create Date: 2026-12-13
"""
from alembic import op
import sqlalchemy as sa

revision = "a3f7c1e9b2d4"
down_revision = "d7b3f9a2c5e8"
branch_labels = None
depends_on = None


def _tables():
    return set(sa.inspect(op.get_bind()).get_table_names())


def _cols(table):
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def _audit_cols():
    return [
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
    ]


def upgrade():
    have = _cols("assets")
    if "tracking_mode" not in have:
        op.add_column("assets", sa.Column("tracking_mode", sa.String(10), nullable=False, server_default="BATCH"))
        op.create_check_constraint("ck_assets_tracking_mode", "assets", "tracking_mode IN ('INDIVIDUAL','BATCH')")
    if "unit_prefix" not in have:
        op.add_column("assets", sa.Column("unit_prefix", sa.String(10), nullable=True))
    if "serial_required" not in have:
        op.add_column("assets", sa.Column("serial_required", sa.Boolean(), nullable=False, server_default=sa.false()))

    tables = _tables()

    if "asset_batches" not in tables:
        op.create_table(
            "asset_batches",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("batch_no", sa.String(30), nullable=False, unique=True),
            sa.Column("asset_code", sa.String(50), sa.ForeignKey("assets.asset_code"), nullable=False),
            sa.Column("origin_project_code", sa.String(50), sa.ForeignKey("projects.project_code"), nullable=False),
            sa.Column("source_type", sa.String(20), nullable=False),
            sa.Column("source_id", sa.Integer(), nullable=False),
            sa.Column("source_line_id", sa.Integer(), nullable=False),
            sa.Column("grn_id", sa.Integer(), sa.ForeignKey("grn_master.id"), nullable=True),
            sa.Column("grn_item_id", sa.Integer(), sa.ForeignKey("grn_items.id"), nullable=True),
            sa.Column("order_id", sa.Integer(), sa.ForeignKey("order_master.id"), nullable=True),
            sa.Column("order_item_id", sa.Integer(), sa.ForeignKey("order_items.id"), nullable=True),
            sa.Column("vendor_id", sa.Integer(), sa.ForeignKey("vendors.id"), nullable=True),
            sa.Column("receipt_date", sa.Date(), nullable=False),
            sa.Column("unit_cost", sa.Numeric(14, 2), nullable=True),
            sa.Column("qty_received", sa.Numeric(14, 3), nullable=False),
            sa.Column("is_reversed", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("reversed_at", sa.DateTime(), nullable=True),
            sa.Column("remarks", sa.Text(), nullable=True),
            *_audit_cols(),
            sa.CheckConstraint("qty_received > 0", name="ck_asset_batch_qty"),
        )
        op.create_index("uq_asset_batch_source", "asset_batches", ["source_type", "source_line_id"], unique=True,
                        postgresql_where=sa.text("is_reversed = false"))
        op.create_index("ix_asset_batch_code_origin", "asset_batches", ["asset_code", "origin_project_code"])
        op.create_index("ix_asset_batch_grn", "asset_batches", ["grn_id"])
        op.create_index("ix_asset_batch_grn_item", "asset_batches", ["grn_item_id"])

    if "asset_units" not in tables:
        op.create_table(
            "asset_units",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("asset_code", sa.String(50), sa.ForeignKey("assets.asset_code"), nullable=False),
            sa.Column("batch_id", sa.Integer(), sa.ForeignKey("asset_batches.id"), nullable=False),
            sa.Column("unit_tag", sa.String(30), nullable=True, unique=True),
            sa.Column("serial_no", sa.String(100), nullable=True),
            sa.Column("make", sa.String(100), nullable=True),
            sa.Column("model_no", sa.String(100), nullable=True),
            sa.Column("owner_project_code", sa.String(50), sa.ForeignKey("projects.project_code"), nullable=False),
            sa.Column("holder_project_code", sa.String(50), sa.ForeignKey("projects.project_code"), nullable=False),
            sa.Column("bucket", sa.String(20), nullable=False),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("location", sa.String(150), nullable=True),
            sa.Column("condition", sa.String(20), nullable=True),
            sa.Column("tagged_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("tagged_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
        )
        op.create_index("uq_asset_unit_serial", "asset_units", ["asset_code", "serial_no"], unique=True,
                        postgresql_where=sa.text("serial_no IS NOT NULL AND is_active = true"))
        op.create_index("ix_asset_unit_holder", "asset_units", ["holder_project_code", "asset_code", "bucket"])
        op.create_index("ix_asset_unit_batch", "asset_units", ["batch_id"])

    if "asset_positions" not in tables:
        op.create_table(
            "asset_positions",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("asset_code", sa.String(50), sa.ForeignKey("assets.asset_code"), nullable=False),
            sa.Column("batch_id", sa.Integer(), sa.ForeignKey("asset_batches.id"), nullable=False),
            sa.Column("owner_project_code", sa.String(50), sa.ForeignKey("projects.project_code"), nullable=False),
            sa.Column("holder_project_code", sa.String(50), sa.ForeignKey("projects.project_code"), nullable=False),
            sa.Column("bucket", sa.String(20), nullable=False),
            sa.Column("qty", sa.Numeric(14, 3), nullable=False, server_default="0"),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.CheckConstraint("qty >= 0", name="ck_asset_position_qty"),
            sa.UniqueConstraint("batch_id", "owner_project_code", "holder_project_code", "bucket",
                                name="uq_asset_position"),
        )
        op.create_index("ix_asset_position_holder", "asset_positions", ["holder_project_code", "asset_code"])
        op.create_index("ix_asset_position_owner", "asset_positions", ["owner_project_code", "asset_code"])

    if "asset_ledger" not in tables:
        op.create_table(
            "asset_ledger",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("txn_date", sa.Date(), nullable=False),
            sa.Column("txn_type", sa.String(30), nullable=False),
            sa.Column("asset_code", sa.String(50), sa.ForeignKey("assets.asset_code"), nullable=False),
            sa.Column("batch_id", sa.Integer(), sa.ForeignKey("asset_batches.id"), nullable=False),
            sa.Column("unit_id", sa.Integer(), sa.ForeignKey("asset_units.id"), nullable=True),
            sa.Column("qty", sa.Numeric(14, 3), nullable=False),
            sa.Column("from_owner", sa.String(50), nullable=True),
            sa.Column("from_holder", sa.String(50), nullable=True),
            sa.Column("from_bucket", sa.String(20), nullable=True),
            sa.Column("to_owner", sa.String(50), nullable=True),
            sa.Column("to_holder", sa.String(50), nullable=True),
            sa.Column("to_bucket", sa.String(20), nullable=True),
            sa.Column("ref_type", sa.String(30), nullable=False),
            sa.Column("ref_id", sa.Integer(), nullable=False),
            sa.Column("ref_line_id", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("ref_no", sa.String(60), nullable=True),
            sa.Column("is_reversal", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("reversed_entry_id", sa.Integer(), sa.ForeignKey("asset_ledger.id"), nullable=True),
            sa.Column("is_reversed", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("remarks", sa.Text(), nullable=True),
            sa.Column("approved_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            *_audit_cols(),
            sa.CheckConstraint("qty > 0", name="ck_asset_ledger_qty"),
        )
        op.create_index("uq_asset_ledger_one_reversal", "asset_ledger", ["reversed_entry_id"], unique=True,
                        postgresql_where=sa.text("is_reversal = true"))
        op.create_index("ix_asset_ledger_code_date", "asset_ledger", ["asset_code", "txn_date"])
        op.create_index("ix_asset_ledger_ref", "asset_ledger", ["ref_type", "ref_id"])
        op.create_index("ix_asset_ledger_unit", "asset_ledger", ["unit_id"])
        op.create_index("ix_asset_ledger_batch", "asset_ledger", ["batch_id"])
        op.execute("""
            CREATE UNIQUE INDEX uq_asset_ledger_ref ON asset_ledger
                (ref_type, ref_id, ref_line_id, txn_type, batch_id, COALESCE(unit_id, 0))
            WHERE is_reversal = false AND is_reversed = false
        """)

    if "asset_opening_registrations" not in tables:
        op.create_table(
            "asset_opening_registrations",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("reg_no", sa.String(30), nullable=False, unique=True),
            sa.Column("reg_uuid", sa.String(36), nullable=False),
            sa.Column("project_code", sa.String(50), sa.ForeignKey("projects.project_code"), nullable=False),
            sa.Column("reg_date", sa.Date(), nullable=False),
            sa.Column("remarks", sa.Text(), nullable=True),
            sa.Column("workflow_status", sa.String(30), nullable=True),
            sa.Column("status", sa.String(30), nullable=True),
            sa.Column("current_level", sa.Integer(), nullable=True),
            sa.Column("locked", sa.Boolean(), nullable=True),
            sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("updated_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("submitted_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("approved_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("rejected_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.Column("submitted_at", sa.DateTime(), nullable=True),
            sa.Column("final_approved_at", sa.DateTime(), nullable=True),
            sa.Column("rejected_at", sa.DateTime(), nullable=True),
            sa.Column("correction_sent_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_asset_opening_registrations_reg_uuid", "asset_opening_registrations",
                        ["reg_uuid"], unique=True)
        op.create_index("ix_asset_opening_registrations_project_code", "asset_opening_registrations",
                        ["project_code"])

    if "asset_opening_lines" not in tables:
        op.create_table(
            "asset_opening_lines",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("registration_id", sa.Integer(),
                      sa.ForeignKey("asset_opening_registrations.id", ondelete="CASCADE"), nullable=False),
            sa.Column("asset_code", sa.String(50), sa.ForeignKey("assets.asset_code"), nullable=False),
            sa.Column("qty", sa.Numeric(14, 3), nullable=False),
            sa.Column("unit_cost", sa.Numeric(14, 2), nullable=True),
            sa.Column("purchase_date", sa.Date(), nullable=True),
            sa.Column("vendor_id", sa.Integer(), sa.ForeignKey("vendors.id"), nullable=True),
            sa.Column("invoice_ref", sa.String(100), nullable=True),
            sa.Column("location", sa.String(150), nullable=True),
            sa.Column("serials", sa.JSON(), nullable=True),
            sa.Column("remarks", sa.Text(), nullable=True),
            sa.CheckConstraint("qty > 0", name="ck_asset_opening_line_qty"),
        )
        op.create_index("ix_asset_opening_lines_registration_id", "asset_opening_lines", ["registration_id"])

    # ── permission pages + approval module (data; kept on downgrade) ──────────
    pages = [
        ("Opening Registration", "am_opening_registration", "/asset-management/opening-registration", 1),
        ("Tag Units", "am_tag_units", "/asset-management/tag-units", 2),
    ]
    conn = op.get_bind()
    for name, code, path, order in pages:
        conn.execute(sa.text("""
            INSERT INTO feature_pages (submodule_id, page_name, page_code, route_path, is_menu_visible, sort_order)
            SELECT fp.submodule_id, :name, :code, :path, TRUE, COALESCE(fp.sort_order, 0) + :ord
            FROM feature_pages fp
            WHERE fp.page_code = 'am_asset_register'
              AND NOT EXISTS (SELECT 1 FROM feature_pages WHERE page_code = :code)
            LIMIT 1"""), {"name": name, "code": code, "path": path, "ord": order})
    conn.execute(sa.text("""
        INSERT INTO module_master (module_code, module_name, status)
        SELECT 'am_opening_registration', 'Opening Registration', 'Active'
        WHERE NOT EXISTS (SELECT 1 FROM module_master WHERE module_code = 'am_opening_registration')"""))


def downgrade():
    tables = _tables()
    for t in ("asset_opening_lines", "asset_opening_registrations", "asset_ledger",
              "asset_positions", "asset_units", "asset_batches"):
        if t in tables:
            op.drop_table(t)
    have = _cols("assets")
    if "serial_required" in have:
        op.drop_column("assets", "serial_required")
    if "unit_prefix" in have:
        op.drop_column("assets", "unit_prefix")
    if "tracking_mode" in have:
        op.drop_constraint("ck_assets_tracking_mode", "assets", type_="check")
        op.drop_column("assets", "tracking_mode")

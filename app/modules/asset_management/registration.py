"""Registration: physical assets enter the register only here.

  * on_grn_approved()      — an approved purchase GRN: one batch per Asset Code line
  * register_receipt()     — shared by GRN, Opening Registration and the backfill
  * tag_units()            — INDIVIDUAL units get tags (+ serials)
  * undo_source()          — reback / cancel of the source document: reversal
                             rows, batch flagged reversed, units deactivated
  * source_blockers()      — what stops that undo (assets used further on)

Purchase GRNs register batches, then earmark them against the project's open
loans (earmarks.py). Site-transfer GRNs move ownership of in-transit quantity
(gin_assets.on_transfer_grn_approved). Customer-supplied and returnable GRNs
are not registered (ASSET_MANAGEMENT_PLAN.md §13).
"""
import zlib
from datetime import date, datetime
from decimal import Decimal

from app.extensions import db
from app.models.asset import Asset
from app.models.assetMgmt import AssetBatch, AssetLedger, AssetUnit

from .common import AssetError, LOCK_BATCH_NO, LOCK_TAG_BASE, d, next_no, whole
from .positions import move, reverse_rows, slot

TXN_LABELS = {
    "GRN_RECEIPT": "GRN receipt",
    "OPENING": "Opening registration",
    "BACKFILL": "Registered from earlier GRN",
    "BACKFILL_ISSUE": "Issued before registration",
    "TAG": "Tagged",
    "ASSIGN": "Issued (custody)",
    "ASSIGN_RETURN": "Returned (custody)",
    "MAINTENANCE_IN": "Sent to maintenance",
    "MAINTENANCE_OUT": "Back from maintenance",
    "DISPOSAL": "Disposed",
}


def asset_code_of(grn_item, order_item=None):
    for row in (grn_item, order_item):
        if row is not None and getattr(row, "is_asset", False) and getattr(row, "asset_code", None):
            return row.asset_code
    return None


def is_individual(asset):
    return (asset.tracking_mode or "BATCH") == "INDIVIDUAL"


def tag_prefix(asset):
    if asset.unit_prefix:
        return asset.unit_prefix.strip().upper()
    cc = asset.cc_code.cc_code if asset.cc_code else ""
    return f"{cc}{asset.asset_code}".upper()


def active_batch_for(source_type, source_line_id):
    return AssetBatch.query.filter_by(source_type=source_type, source_line_id=source_line_id,
                                      is_reversed=False).first()


def register_receipt(*, asset, project_code, qty, source_type, source_id, source_line_id,
                     ref_no, receipt_date, txn_type, user_id=None, unit_cost=None,
                     grn_id=None, grn_item_id=None, order_id=None, order_item_id=None,
                     vendor_id=None, location=None, serials=None, remarks=None):
    """Create a batch + its AVAILABLE position (+ units for INDIVIDUAL). Idempotent."""
    existing = active_batch_for(source_type, source_line_id)
    if existing:
        return existing
    if (asset.status or "Active") != "Active":
        raise AssetError(f"Asset Code {asset.asset_code} is not active")
    qty = d(qty)
    if qty <= 0:
        raise AssetError(f"{asset.asset_code}: quantity must be more than 0")
    individual = is_individual(asset)
    count = whole(qty, f"{asset.asset_name} ({asset.asset_code})") if individual else None

    batch = AssetBatch(
        batch_no=next_no(AssetBatch, "batch_no", "AB-", LOCK_BATCH_NO, width=6),
        asset_code=asset.asset_code, origin_project_code=project_code,
        source_type=source_type, source_id=source_id, source_line_id=source_line_id,
        grn_id=grn_id, grn_item_id=grn_item_id, order_id=order_id, order_item_id=order_item_id,
        vendor_id=vendor_id, receipt_date=receipt_date or date.today(), unit_cost=unit_cost,
        qty_received=qty, remarks=remarks, created_by=user_id,
    )
    db.session.add(batch)
    db.session.flush()

    move(batch, qty, txn_type=txn_type, ref_type=source_type, ref_id=source_id,
         ref_line_id=source_line_id, ref_no=ref_no, dst=slot(project_code),
         txn_date=batch.receipt_date, user_id=user_id)

    if individual:
        units = [AssetUnit(asset_code=asset.asset_code, batch_id=batch.id,
                           owner_project_code=project_code, holder_project_code=project_code,
                           bucket="AVAILABLE", location=location) for _ in range(count)]
        db.session.add_all(units)
        db.session.flush()
        if serials:
            tag_units(batch, [{"serialNo": s} for s in serials], user_id)
    return batch


def on_grn_approved(grn, user_id=None):
    """Final approval of a GRN (same transaction): register its Asset Code lines."""
    from app.modules.finance.accounting.perpetual_inventory_config import (
        GRN_PURCHASE_CATEGORIES, GRN_TRANSFER_CATEGORIES, normalise_category,
    )
    category = normalise_category(grn.received_category)
    if category in GRN_TRANSFER_CATEGORIES:
        # site transfer received: ownership moves, no new batch (§4.5)
        from .gin_assets import on_transfer_grn_approved
        on_transfer_grn_approved(grn, user_id)
        return []
    if category not in GRN_PURCHASE_CATEGORIES:
        return []
    batches = []
    for gi in grn.items:
        oi = gi.order_item
        code = asset_code_of(gi, oi)
        qty = d(gi.current_received_qty)
        if not code or qty <= 0:
            continue
        asset = Asset.query.filter_by(asset_code=code).first()
        if not asset:
            raise AssetError(f"GRN {grn.grn_no}: Asset Code {code} not found")
        batches.append(register_receipt(
            asset=asset, project_code=grn.project_code, qty=qty,
            source_type="GRN", source_id=grn.id, source_line_id=gi.id, ref_no=grn.grn_no,
            receipt_date=grn.grn_date, txn_type="GRN_RECEIPT", user_id=user_id,
            unit_cost=oi.rate if oi is not None else None,
            grn_id=grn.id, grn_item_id=gi.id, order_id=grn.order_id,
            order_item_id=gi.order_item_id, vendor_id=grn.vendor_id,
            location=gi.store_location,
        ))
    # the borrower's new stock repays its open loans first (C1/C2)
    from .earmarks import on_borrower_grn
    on_borrower_grn(grn, batches, user_id)
    return batches


# ── tagging ──────────────────────────────────────────────────────────────────

def _next_tag_numbers(prefix, n):
    db.session.execute(db.text("SELECT pg_advisory_xact_lock(:k)"),
                       {"k": LOCK_TAG_BASE + zlib.crc32(prefix.encode()) % 100_000})
    rows = db.session.query(AssetUnit.unit_tag).filter(AssetUnit.unit_tag.like(f"{prefix}-%")).all()
    top = 0
    for (tag,) in rows:
        try:
            top = max(top, int(tag[len(prefix) + 1:]))
        except ValueError:
            continue
    return [f"{prefix}-{top + i:04d}" for i in range(1, n + 1)]


def tag_units(batch, items, user_id=None):
    """
    Tag untagged units of an INDIVIDUAL batch. items: [{unitId?, serialNo?, make?, modelNo?, location?}]
    — without unitId the next untagged units (oldest first) are used.
    """
    asset = Asset.query.filter_by(asset_code=batch.asset_code).first()
    if not is_individual(asset):
        raise AssetError(f"{asset.asset_code} is tracked by quantity (batch mode) — nothing to tag")
    if batch.is_reversed:
        raise AssetError("This batch was reversed")
    items = [i or {} for i in (items or [])]
    if not items:
        raise AssetError("Nothing to tag")

    untagged = (AssetUnit.query.filter_by(batch_id=batch.id, is_active=True, unit_tag=None)
                .order_by(AssetUnit.id).populate_existing().with_for_update().all())
    by_id = {u.id: u for u in untagged}
    picked, free = [], [u for u in untagged]
    for it in items:
        uid_ = it.get("unitId")
        if uid_:
            u = by_id.get(int(uid_))
            if not u:
                raise AssetError(f"Unit #{uid_} is not an untagged unit of batch {batch.batch_no}")
        else:
            u = next((x for x in free if x not in picked), None)
            if not u:
                raise AssetError(f"Batch {batch.batch_no} has only {len(untagged)} untagged unit(s)")
        if u in picked:
            raise AssetError("The same unit is listed twice")
        picked.append(u)

    serials = []
    for it in items:
        s = (it.get("serialNo") or "").strip() or None
        if asset.serial_required and not s:
            raise AssetError(f"{asset.asset_name}: serial number is required for every unit")
        if s:
            if s.lower() in (x.lower() for x in serials):
                raise AssetError(f"Serial {s} is entered twice")
            serials.append(s)
    if serials:
        clash = AssetUnit.query.filter(AssetUnit.asset_code == asset.asset_code, AssetUnit.is_active.is_(True),
                                       db.func.lower(AssetUnit.serial_no).in_([s.lower() for s in serials])).first()
        if clash:
            raise AssetError(f"Serial {clash.serial_no} is already on unit {clash.unit_tag or clash.id}", 409)

    tags = _next_tag_numbers(tag_prefix(asset), len(picked))
    now = datetime.utcnow()
    for u, it, tag in zip(picked, items, tags):
        u.unit_tag = tag
        u.serial_no = (it.get("serialNo") or "").strip() or None
        u.make = (it.get("make") or "").strip() or u.make
        u.model_no = (it.get("modelNo") or "").strip() or u.model_no
        u.location = (it.get("location") or "").strip() or u.location
        u.tagged_by, u.tagged_at = user_id, now
    db.session.flush()
    for u in picked:
        here = slot(u.owner_project_code, u.holder_project_code, u.bucket)
        move(batch, 1, txn_type="TAG", ref_type="TAG", ref_id=batch.id, ref_line_id=u.id,
             ref_no=u.unit_tag, src=here, dst=here, unit_ids=[u.id], user_id=user_id,
             remarks=f"Serial {u.serial_no}" if u.serial_no else None)
    return picked


# ── reversal of the source document ─────────────────────────────────────────

def _batches_of(source_type, source_id):
    return AssetBatch.query.filter_by(source_type=source_type, source_id=source_id, is_reversed=False).all()


def source_blockers(source_type, source_id):
    """
    Movements that stop undoing a GRN / opening registration: anything recorded
    on its batches other than the receipt itself and tagging.
    [{doc_no, label}] — empty when it can be undone.
    """
    out = []
    for b in _batches_of(source_type, source_id):
        rows = (AssetLedger.query
                .filter(AssetLedger.batch_id == b.id, AssetLedger.is_reversal.is_(False),
                        AssetLedger.is_reversed.is_(False))
                .filter(db.not_(db.and_(AssetLedger.ref_type == source_type, AssetLedger.ref_id == source_id)))
                .filter(AssetLedger.txn_type != "TAG")
                .filter(AssetLedger.ref_type != "EARMARK")
                .all())
        for r in rows:
            out.append({"doc_no": r.ref_no or f"#{r.ref_id}",
                        "label": f"Asset {TXN_LABELS.get(r.txn_type, r.txn_type.replace('_', ' ').title())}"
                                 f" ({b.batch_no})"})
    seen, uniq = set(), []
    for o in out:
        k = (o["doc_no"], o["label"])
        if k not in seen:
            seen.add(k)
            uniq.append(o)
    return uniq


def undo_source(source_type, source_id, user_id=None, remarks=None):
    """Reverse the registration made by a GRN / opening registration."""
    blockers = source_blockers(source_type, source_id)
    if blockers:
        shown = ", ".join(f"{b['label']} {b['doc_no']}" for b in blockers[:5])
        raise AssetError(f"Assets of this document are used further on: {shown}. Undo those first.", 409)
    now = datetime.utcnow()
    for b in _batches_of(source_type, source_id):
        db.session.query(AssetBatch.id).filter(AssetBatch.id == b.id).with_for_update().first()
        rows = AssetLedger.query.filter_by(batch_id=b.id, is_reversal=False, is_reversed=False).all()
        reverse_rows(rows, user_id, remarks, reactivate_units=False)
        AssetUnit.query.filter_by(batch_id=b.id).update({"is_active": False}, synchronize_session=False)
        b.is_reversed, b.reversed_at = True, now
    db.session.flush()


# hooks named in workflow/unapprove.py and reversal_service.cancel_document
def undo_grn(record, user_id=None, remarks=None):
    from .earmarks import release_for_grn
    remarks = remarks or f"GRN {record.grn_no} undone"
    release_for_grn(record, user_id, remarks)
    undo_source("GRN", record.id, user_id, remarks)
    # site transfer receipt: give the quantity back to the sender's in-transit
    rows = AssetLedger.query.filter_by(ref_type="GRN", ref_id=record.id, txn_type="SITE_TRANSFER_IN",
                                       is_reversal=False, is_reversed=False).all()
    if rows:
        reverse_rows(rows, user_id, remarks)


def undo_gin(record, user_id=None, remarks=None):
    """Kept for callers of the P1 name — see gin_assets.undo_gin."""
    from .gin_assets import undo_gin as _undo
    _undo(record, user_id, remarks)


def _grn_blockers(grn_id):
    from .earmarks import grn_earmark_blockers
    out = [f"{b['label']} {b['doc_no']}" for b in source_blockers("GRN", grn_id)]
    out += grn_earmark_blockers(grn_id)
    # site transfer receipt whose quantity moved on at this project
    from app.models.assetMgmt import AssetPosition
    for r in AssetLedger.query.filter_by(ref_type="GRN", ref_id=grn_id, txn_type="SITE_TRANSFER_IN",
                                         is_reversal=False, is_reversed=False).all():
        pos = AssetPosition.query.filter_by(batch_id=r.batch_id, owner_project_code=r.to_owner,
                                            holder_project_code=r.to_holder, bucket=r.to_bucket).first()
        if not pos or d(pos.qty) < d(r.qty):
            out.append(f"Asset site transfer moved on at {r.to_holder}")
            break
    return list(dict.fromkeys(out))


def grn_blocker_dicts(grn_id):
    """delete_manager special check 'grn_asset_usage'."""
    return [{"doc_no": s, "module_code": "ASSET", "label": "Asset", "record_id": None}
            for s in _grn_blockers(grn_id)]


def grn_blocker_strings(record):
    return _grn_blockers(record.id)


def has_receipts(asset_code):
    return db.session.query(AssetBatch.id).filter_by(asset_code=asset_code).first() is not None

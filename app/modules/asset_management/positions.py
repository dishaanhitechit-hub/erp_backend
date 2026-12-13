"""The one place asset quantities change.

move()            quantity from one position to another (or in / out of the
                  system) + its ledger row(s), in the caller's transaction
reverse_rows()    undo ledger rows by adding reversal rows (never deletes)

Concurrency: every position touched is upserted then locked with
SELECT … FOR UPDATE in a fixed (sorted) order, so two users moving the same
batch queue up instead of both succeeding; the second one sees the reduced
quantity. Unit rows (INDIVIDUAL) are locked too and must be where the move
says they are. CHECK (qty >= 0) on asset_positions is the last guard.

Idempotency: a move whose ledger key (ref_type, ref_id, ref_line_id,
txn_type, batch, unit) already has an active row is a no-op, so processing
the same document line twice changes nothing.
"""
from collections import namedtuple
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.extensions import db
from app.models.assetMgmt import AssetLedger, AssetPosition, AssetUnit, BUCKETS

from .common import AssetError, d

Slot = namedtuple("Slot", "owner holder bucket")


def slot(owner, holder=None, bucket="AVAILABLE"):
    return Slot(owner, holder or owner, bucket)


def _key(batch_id, s):
    return (batch_id, s.owner, s.holder, s.bucket)


def _lock_position(batch, s):
    if s.bucket not in BUCKETS:
        raise AssetError(f"Unknown bucket {s.bucket}")
    db.session.execute(
        pg_insert(AssetPosition.__table__)
        .values(asset_code=batch.asset_code, batch_id=batch.id, owner_project_code=s.owner,
                holder_project_code=s.holder, bucket=s.bucket, qty=0, updated_at=datetime.utcnow())
        .on_conflict_do_nothing(constraint="uq_asset_position")
    )
    return (AssetPosition.query
            .filter_by(batch_id=batch.id, owner_project_code=s.owner,
                       holder_project_code=s.holder, bucket=s.bucket)
            .populate_existing().with_for_update().one())


def lock_positions(batch, slots):
    """{slot: locked AssetPosition}, locked in sorted key order (no deadlocks)."""
    out = {}
    for s in sorted({s for s in slots if s}, key=lambda s: _key(batch.id, s)):
        out[s] = _lock_position(batch, s)
    return out


def _lock_units(unit_ids):
    units = (AssetUnit.query.filter(AssetUnit.id.in_(unit_ids))
             .order_by(AssetUnit.id).populate_existing().with_for_update().all())
    if len(units) != len(set(unit_ids)):
        raise AssetError("Some units were not found")
    return units


def _active_row(batch_id, ref_type, ref_id, ref_line_id, txn_type, unit_id):
    return AssetLedger.query.filter_by(
        ref_type=ref_type, ref_id=ref_id, ref_line_id=ref_line_id or 0, txn_type=txn_type,
        batch_id=batch_id, unit_id=unit_id, is_reversal=False, is_reversed=False,
    ).first()


def _label(s):
    if s is None:
        return "outside"
    return f"{s.holder} / {s.bucket.lower().replace('_', ' ')}"


def move(batch, qty, *, txn_type, ref_type, ref_id, ref_line_id=0, ref_no=None,
         src=None, dst=None, unit_ids=None, txn_date=None, user_id=None,
         approved_by=None, remarks=None, require_tagged=True, loan_id=None, units_expected=None):
    """
    Move `qty` of `batch` from position `src` to `dst` (Slot; None = outside the
    system) and write the ledger. With unit_ids (INDIVIDUAL) qty must equal the
    number of units and one ledger row is written per unit.

    loan_id tags the rows for the Loan Ledger. units_expected=False refuses
    unit_ids (BATCH codes); True requires them (INDIVIDUAL codes).

    Returns the new ledger rows ([] when the same move was already recorded).
    """
    qty = d(qty)
    if qty <= 0:
        raise AssetError("Quantity must be more than 0")
    if src is None and dst is None:
        raise AssetError("A movement needs a source or a destination")
    unit_ids = sorted(set(unit_ids or []))
    if units_expected is True and not unit_ids:
        raise AssetError(f"{batch.asset_code} is tracked unit by unit — pick the units (tags)")
    if units_expected is False and unit_ids:
        raise AssetError(f"{batch.asset_code} is tracked by quantity — units cannot be picked")
    if unit_ids and qty != Decimal(len(unit_ids)):
        raise AssetError(f"{len(unit_ids)} unit(s) picked for a quantity of {qty:g}")

    # idempotency: same document line already recorded → nothing to do
    keys = unit_ids or [None]
    done = [u for u in keys if _active_row(batch.id, ref_type, ref_id, ref_line_id, txn_type, u)]
    if done and len(done) == len(keys):
        return []
    if done:
        raise AssetError(f"{ref_no or ref_type} was partly recorded already — contact the administrator")

    positions = lock_positions(batch, [src, dst])
    same = src is not None and src == dst
    if src is not None:
        have = d(positions[src].qty)
        if have < qty:
            raise AssetError(
                f"Only {have:g} of {batch.asset_code} (batch {batch.batch_no}) at {_label(src)}; "
                f"{qty:g} needed", 409)

    units = []
    if unit_ids:
        units = _lock_units(unit_ids)
        for u in units:
            if u.batch_id != batch.id or not u.is_active:
                raise AssetError(f"Unit {u.unit_tag or u.id} is not an active unit of batch {batch.batch_no}")
            if require_tagged and not u.unit_tag:
                raise AssetError("Untagged units cannot be moved — tag them first")
            if src is not None and Slot(u.owner_project_code, u.holder_project_code, u.bucket) != src:
                raise AssetError(f"Unit {u.unit_tag} is at {u.holder_project_code} / {u.bucket.lower()}, "
                                 f"not at {_label(src)}", 409)

    if not same:
        if src is not None:
            positions[src].qty = d(positions[src].qty) - qty
        if dst is not None:
            positions[dst].qty = d(positions[dst].qty) + qty
        for u in units:
            if dst is None:
                u.is_active = False
            else:
                u.owner_project_code, u.holder_project_code, u.bucket = dst.owner, dst.holder, dst.bucket

    rows = []
    for u in (units or [None]):
        row = AssetLedger(
            txn_date=txn_date or date.today(), txn_type=txn_type,
            asset_code=batch.asset_code, batch_id=batch.id, unit_id=u.id if u else None,
            qty=Decimal("1") if u else qty,
            from_owner=src.owner if src else None, from_holder=src.holder if src else None,
            from_bucket=src.bucket if src else None,
            to_owner=dst.owner if dst else None, to_holder=dst.holder if dst else None,
            to_bucket=dst.bucket if dst else None,
            ref_type=ref_type, ref_id=ref_id, ref_line_id=ref_line_id or 0, ref_no=ref_no,
            remarks=remarks, created_by=user_id, approved_by=approved_by, loan_id=loan_id,
        )
        db.session.add(row)
        rows.append(row)
    db.session.flush()
    return rows


def _slot_of(row, side):
    owner, holder, bucket = (getattr(row, f"{side}_owner"), getattr(row, f"{side}_holder"),
                              getattr(row, f"{side}_bucket"))
    return Slot(owner, holder, bucket) if bucket else None


def reverse_rows(rows, user_id=None, remarks=None, reactivate_units=True):
    """
    Undo ledger rows, newest first: quantity goes back from `to` to `from`, a
    reversal row (is_reversal, reversed_entry_id) is added and the original is
    flagged is_reversed. Fails (AssetError) when the quantity has moved on since.
    """
    from app.models.assetMgmt import AssetBatch
    out = []
    for row in sorted(rows, key=lambda r: r.id, reverse=True):
        if row.is_reversal or row.is_reversed:
            continue
        batch = AssetBatch.query.get(row.batch_id)
        src, dst = _slot_of(row, "from"), _slot_of(row, "to")
        positions = lock_positions(batch, [src, dst])
        qty = d(row.qty)
        if src != dst:
            if dst is not None:
                have = d(positions[dst].qty)
                if have < qty:
                    raise AssetError(
                        f"{row.ref_no or row.ref_type}: {batch.asset_code} batch {batch.batch_no} has moved on "
                        f"(only {have:g} left at {_label(dst)}) — undo the later movements first", 409)
                positions[dst].qty = have - qty
            if src is not None:
                positions[src].qty = d(positions[src].qty) + qty
            if row.unit_id:
                u = _lock_units([row.unit_id])[0]
                if src is None:
                    pass                    # unit entered here; the caller deactivates it
                else:
                    u.owner_project_code, u.holder_project_code, u.bucket = src.owner, src.holder, src.bucket
                    if reactivate_units:
                        u.is_active = True
        rev = AssetLedger(
            txn_date=date.today(), txn_type=row.txn_type, asset_code=row.asset_code,
            batch_id=row.batch_id, unit_id=row.unit_id, qty=row.qty,
            from_owner=row.to_owner, from_holder=row.to_holder, from_bucket=row.to_bucket,
            to_owner=row.from_owner, to_holder=row.from_holder, to_bucket=row.from_bucket,
            ref_type=row.ref_type, ref_id=row.ref_id, ref_line_id=row.ref_line_id, ref_no=row.ref_no,
            is_reversal=True, reversed_entry_id=row.id, loan_id=row.loan_id,
            remarks=(f"Reversal: {remarks}" if remarks else "Reversal")[:1000], created_by=user_id,
        )
        row.is_reversed = True
        db.session.add(rev)
        out.append(rev)
    db.session.flush()
    return out

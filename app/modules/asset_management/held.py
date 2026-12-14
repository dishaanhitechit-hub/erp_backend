"""Picking assets that are physically HELD at a project (own or borrowed) in a
bucket — for custody, maintenance and disposal. Loans use loans.allocate,
which picks only the project's own free stock."""
from decimal import Decimal

from app.extensions import db
from app.models.asset import Asset
from app.models.assetMgmt import AssetBatch, AssetPosition, AssetUnit

from .common import AssetError, d
from .registration import is_individual

BUCKET_TEXT = {"AVAILABLE": "free", "IN_USE": "in use", "MAINTENANCE": "in maintenance", "DAMAGED": "damaged"}


def get_asset(code):
    asset = Asset.query.filter_by(asset_code=(code or "").strip()).first()
    if not asset:
        raise AssetError(f"Asset Code {code or ''} not found", 404)
    return asset


def held_positions(asset_code, project, bucket, batch_id=None, own_only=False):
    """(position, batch) held at `project` in `bucket`, own stock first, then oldest."""
    q = (db.session.query(AssetPosition, AssetBatch)
         .join(AssetBatch, AssetBatch.id == AssetPosition.batch_id)
         .filter(AssetPosition.asset_code == asset_code, AssetPosition.holder_project_code == project,
                 AssetPosition.bucket == bucket, AssetPosition.qty > 0, AssetBatch.is_reversed.is_(False)))
    if own_only:
        q = q.filter(AssetPosition.owner_project_code == project)
    if batch_id:
        q = q.filter(AssetBatch.id == int(batch_id))
    rows = q.order_by(AssetBatch.receipt_date, AssetBatch.id).all()
    return sorted(rows, key=lambda r: r[0].owner_project_code != project)   # stable: own first


def allocate_held(asset, project, qty, bucket="AVAILABLE", batch_id=None, unit_ids=None, own_only=False):
    """[(batch, owner, qty, unit_ids)] covering `qty` held at `project` in `bucket`."""
    text = BUCKET_TEXT.get(bucket, bucket.lower())
    unit_ids = [int(u) for u in (unit_ids or [])]
    if unit_ids:
        if len(set(unit_ids)) != len(unit_ids):
            raise AssetError("The same unit is picked twice")
        units = AssetUnit.query.filter(AssetUnit.id.in_(unit_ids)).all()
        if len(units) != len(unit_ids):
            raise AssetError("Some picked units were not found")
        groups = {}
        for u in units:
            name = u.unit_tag or f"#{u.id}"
            if u.asset_code != asset.asset_code or not u.is_active:
                raise AssetError(f"Unit {name} is not an active unit of {asset.asset_code}")
            if not u.unit_tag:
                raise AssetError("Untagged units cannot be moved — tag them first")
            if batch_id and u.batch_id != int(batch_id):
                raise AssetError(f"Unit {name} is not in the chosen batch")
            if u.holder_project_code != project or u.bucket != bucket:
                where = BUCKET_TEXT.get(u.bucket, u.bucket.lower().replace("_", " "))
                raise AssetError(f"Unit {name} is {where} at {u.holder_project_code}, not {text} here", 409)
            if own_only and u.owner_project_code != project:
                raise AssetError(f"Unit {name} belongs to {u.owner_project_code} (borrowed) — "
                                 "only the owner can do this", 409)
            groups.setdefault((u.batch_id, u.owner_project_code), []).append(u.id)
        return [(AssetBatch.query.get(b), owner, Decimal(len(ids)), sorted(ids))
                for (b, owner), ids in sorted(groups.items())]
    if is_individual(asset):
        raise AssetError(f"{asset.asset_code} is tracked unit by unit — pick the units (tags)")
    qty, out = d(qty), []
    left = qty
    for pos, batch in held_positions(asset.asset_code, project, bucket, batch_id, own_only):
        if left <= 0:
            break
        take = min(left, d(pos.qty))
        out.append((batch, pos.owner_project_code, take, None))
        left -= take
    if left > 0:
        raise AssetError(f"Only {qty - left:g} of {asset.asset_code} {text} at {project}"
                         f"{' in the chosen batch' if batch_id else ''}; {qty:g} needed", 409)
    return out


def held_view(args):
    """Picker for custody / maintenance / disposal.
    Without assetCode: Asset Codes held at the project in the bucket, with qty.
    With assetCode: batches (qty per batch, owners) and the tagged units there."""
    from app.models.assetMgmt import AssetUnit as U
    from app.response import res
    from .common import f, iso
    p = (args.get("projectCode") or "").strip()
    bucket = (args.get("bucket") or "AVAILABLE").upper()
    own = args.get("ownOnly") in ("1", "true")
    if not p:
        raise AssetError("projectCode required")
    code = (args.get("assetCode") or "").strip()
    if not code:
        q = (db.session.query(AssetPosition.asset_code, db.func.sum(AssetPosition.qty))
             .filter(AssetPosition.holder_project_code == p, AssetPosition.bucket == bucket, AssetPosition.qty > 0))
        if own:
            q = q.filter(AssetPosition.owner_project_code == p)
        rows = q.group_by(AssetPosition.asset_code).all()
        names = {a.asset_code: a for a in Asset.query.filter(Asset.asset_code.in_([r[0] for r in rows] or ["-"]))}
        return res("Held", [{"assetCode": c, "assetName": names[c].asset_name if c in names else None,
                             "trackingMode": (names[c].tracking_mode if c in names else None) or "BATCH",
                             "qty": f(qv)} for c, qv in sorted(rows)], 200)
    asset = get_asset(code)
    per = {}
    for pos, b in held_positions(code, p, bucket, own_only=own):
        r = per.setdefault(b.id, {"batchId": b.id, "batchNo": b.batch_no, "receiptDate": iso(b.receipt_date),
                                  "unitCost": f(b.unit_cost), "free": Decimal(0), "owners": []})
        r["free"] += d(pos.qty)
        if pos.owner_project_code not in r["owners"]:
            r["owners"].append(pos.owner_project_code)
    out = []
    for r in per.values():
        uq = U.query.filter_by(batch_id=r["batchId"], holder_project_code=p, bucket=bucket, is_active=True)
        if own:
            uq = uq.filter_by(owner_project_code=p)
        units = uq.order_by(U.id).all()
        r["units"] = [{"id": u.id, "unitTag": u.unit_tag, "serialNo": u.serial_no, "owner": u.owner_project_code,
                       "custodianName": u.custodian_name} for u in units if u.unit_tag]
        r["untagged"] = sum(1 for u in units if not u.unit_tag)
        r["free"] = f(r["free"])
        out.append(r)
    return res("Held", {"assetCode": code, "assetName": asset.asset_name,
                        "trackingMode": asset.tracking_mode or "BATCH", "bucket": bucket,
                        "totalFree": f(sum((d(r["free"]) for r in out), Decimal(0))), "batches": out}, 200)

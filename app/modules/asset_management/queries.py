"""Read-only views of the asset register (all quantities come from asset_positions)."""
from collections import defaultdict
from decimal import Decimal

from sqlalchemy import func, or_
from sqlalchemy.orm import selectinload

from app.extensions import db
from app.utils.pagination import paginate_query
from app.models.asset import Asset
from app.models.assetMgmt import AssetBatch, AssetLedger, AssetOpeningRegistration, AssetPosition, AssetUnit
from app.models.user import User
from app.response import res

from .common import AssetError, f, iso, parse_date, ts
from .registration import TXN_LABELS

SOURCE_LABELS = {"GRN": "GRN", "OPENING": "Opening Registration", "BACKFILL": "GRN (registered later)"}


def _project_filter(col_owner, col_holder, project_code):
    if not project_code:
        return None
    return or_(col_owner == project_code, col_holder == project_code)


def _asset_info(codes):
    if not codes:
        return {}
    rows = (Asset.query.options(selectinload(Asset.cc_code), selectinload(Asset.category), selectinload(Asset.unit))
            .filter(Asset.asset_code.in_(list(codes))).all())
    return {a.asset_code: a for a in rows}


def _asset_dict(a):
    return {
        "assetCode": a.asset_code if a else None,
        "assetName": a.asset_name if a else None,
        "assetDisplayCode": (f"{a.cc_code.cc_code}{a.asset_code}" if a and a.cc_code else (a.asset_code if a else None)),
        "categoryName": a.category.category_name if a and a.category else None,
        "unit": a.unit.unit_name if a and a.unit else None,
        "trackingMode": (a.tracking_mode or "BATCH") if a else None,
        "serialRequired": bool(a.serial_required) if a else False,
    }


def _codes_with_number(search):
    """Asset Codes having a batch no., vendor batch / lot no., tag or serial like `search`."""
    like = "%" + search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    codes = {c for (c,) in db.session.query(AssetBatch.asset_code).filter(
        AssetBatch.is_reversed.is_(False),
        or_(AssetBatch.batch_no.ilike(like), AssetBatch.supplier_batch_no.ilike(like))).distinct()}
    codes |= {c for (c,) in db.session.query(AssetUnit.asset_code).filter(
        AssetUnit.is_active.is_(True),
        or_(AssetUnit.unit_tag.ilike(like), AssetUnit.serial_no.ilike(like))).distinct()}
    return codes


def register(args):
    """
    One row per Asset Code for a project (or the whole company without projectCode):
    owned / held / available / lent out / borrowed / per bucket / pending tagging.
    """
    p = (args.get("projectCode") or "").strip() or None
    q = (db.session.query(AssetPosition.asset_code, AssetPosition.owner_project_code,
                          AssetPosition.holder_project_code, AssetPosition.bucket,
                          func.sum(AssetPosition.qty))
         .filter(AssetPosition.qty > 0)
         .group_by(AssetPosition.asset_code, AssetPosition.owner_project_code,
                   AssetPosition.holder_project_code, AssetPosition.bucket))
    cond = _project_filter(AssetPosition.owner_project_code, AssetPosition.holder_project_code, p)
    if cond is not None:
        q = q.filter(cond)

    agg = defaultdict(lambda: {"owned": Decimal(0), "held": Decimal(0), "available": Decimal(0),
                               "lentOut": Decimal(0), "borrowed": Decimal(0), "buckets": defaultdict(Decimal)})
    for code, owner, holder, bucket, qty in q.all():
        a = agg[code]
        if p is None or owner == p:
            a["owned"] += qty
        if p is None or holder == p:
            a["held"] += qty
            a["buckets"][bucket] += qty
        if (p is None and owner == holder or owner == p and holder == p) and bucket == "AVAILABLE":
            a["available"] += qty
        if p is not None and owner == p and holder != p:
            a["lentOut"] += qty
        if p is not None and holder == p and owner != p:
            a["borrowed"] += qty
        if p is None and owner != holder:
            a["lentOut"] += qty

    # tagged active units held here, per code
    uq = (db.session.query(AssetUnit.asset_code, func.count(AssetUnit.id))
          .filter(AssetUnit.is_active.is_(True), AssetUnit.unit_tag.isnot(None)))
    if p:
        uq = uq.filter(AssetUnit.holder_project_code == p)
    tagged = dict(uq.group_by(AssetUnit.asset_code).all())

    bq = db.session.query(AssetBatch.asset_code, func.count(AssetBatch.id)).filter(AssetBatch.is_reversed.is_(False))
    if p:
        bq = bq.filter(AssetBatch.origin_project_code == p)
    batch_counts = dict(bq.group_by(AssetBatch.asset_code).all())

    search = (args.get("search") or "").strip().lower()
    by_number = _codes_with_number(search) if search else set()
    info = _asset_info(agg.keys())
    out = []
    for code, a in agg.items():
        asset = info.get(code)
        row = _asset_dict(asset)
        text = f"{code} {row['assetName'] or ''} {row['assetDisplayCode'] or ''} {row['categoryName'] or ''}"
        if search and code not in by_number and search not in text.lower():
            continue
        individual = row["trackingMode"] == "INDIVIDUAL"
        row.update({
            "owned": f(a["owned"]), "held": f(a["held"]), "available": f(a["available"]),
            "lentOut": f(a["lentOut"]), "borrowed": f(a["borrowed"]),
            "buckets": {k: f(v) for k, v in a["buckets"].items()},
            "batches": batch_counts.get(code, 0),
            "pendingTag": max(int(a["held"]) - int(tagged.get(code, 0)), 0) if individual else None,
        })
        out.append(row)
    out.sort(key=lambda r: (r["assetName"] or "").lower())
    return res("Asset register", out, 200)


def _batch_row(b, p=None, pos=None, tagged=None, openings=None):
    grn = b.grn
    order = b.order
    out = {
        "id": b.id, "batchNo": b.batch_no, "assetCode": b.asset_code,
        "originProjectCode": b.origin_project_code,
        "sourceType": b.source_type, "sourceLabel": SOURCE_LABELS.get(b.source_type, b.source_type),
        "sourceId": b.source_id,
        "grnId": b.grn_id, "grnNo": grn.grn_no if grn else None, "grnUuid": grn.grn_uuid if grn else None,
        "orderId": b.order_id, "orderNo": order.order_no if order else None,
        "vendorName": b.vendor.ledger_name if b.vendor else None,
        "supplierBatchNo": b.supplier_batch_no,
        "receiptDate": iso(b.receipt_date), "unitCost": f(b.unit_cost), "qtyReceived": f(b.qty_received),
        "isReversed": bool(b.is_reversed), "remarks": b.remarks,
        "createdTs": b.created_at.isoformat() + "Z" if b.created_at else None,
    }
    if b.source_type == "OPENING":
        reg = AssetOpeningRegistration.query.get(b.source_id) if openings is None else openings.get(b.source_id)
        out["sourceNo"], out["sourceUuid"] = (reg.reg_no, reg.reg_uuid) if reg else (None, None)
    else:
        out["sourceNo"], out["sourceUuid"] = out["grnNo"], out["grnUuid"]
    if pos is not None:
        here = [x for x in pos if p is None or x.holder_project_code == p or x.owner_project_code == p]
        out["available"] = f(sum((x.qty for x in here if x.bucket == "AVAILABLE"
                                  and (p is None or (x.owner_project_code == p and x.holder_project_code == p))),
                                 Decimal(0)))
        out["held"] = f(sum((x.qty for x in here if p is None or x.holder_project_code == p), Decimal(0)))
    if tagged is not None:
        out["tagged"] = tagged.get(b.id, 0)
    return out


def batches(args):
    p = (args.get("projectCode") or "").strip() or None
    q = AssetBatch.query
    if p:
        ids = {r[0] for r in db.session.query(AssetPosition.batch_id).filter(
            _project_filter(AssetPosition.owner_project_code, AssetPosition.holder_project_code, p),
            AssetPosition.qty > 0).all()}
        q = q.filter(or_(AssetBatch.origin_project_code == p, AssetBatch.id.in_(ids or [-1])))
    if args.get("assetCode"):
        q = q.filter(AssetBatch.asset_code == args["assetCode"])
    if args.get("includeReversed") not in ("1", "true"):
        q = q.filter(AssetBatch.is_reversed.is_(False))
    rows = (q.options(selectinload(AssetBatch.grn), selectinload(AssetBatch.order), selectinload(AssetBatch.vendor))
            .order_by(AssetBatch.receipt_date.desc(), AssetBatch.id.desc()).all())
    openings = {r.id: r for r in AssetOpeningRegistration.query.filter(
        AssetOpeningRegistration.id.in_({b.source_id for b in rows if b.source_type == "OPENING"}))}
    ids = [b.id for b in rows]
    pos = defaultdict(list)
    for x in AssetPosition.query.filter(AssetPosition.batch_id.in_(ids or [-1]), AssetPosition.qty > 0).all():
        pos[x.batch_id].append(x)
    tagged = dict(db.session.query(AssetUnit.batch_id, func.count(AssetUnit.id))
                  .filter(AssetUnit.batch_id.in_(ids or [-1]), AssetUnit.is_active.is_(True),
                          AssetUnit.unit_tag.isnot(None)).group_by(AssetUnit.batch_id).all())
    untagged = dict(db.session.query(AssetUnit.batch_id, func.count(AssetUnit.id))
                    .filter(AssetUnit.batch_id.in_(ids or [-1]), AssetUnit.is_active.is_(True),
                            AssetUnit.unit_tag.is_(None)).group_by(AssetUnit.batch_id).all())
    info = _asset_info({b.asset_code for b in rows})
    out = []
    for b in rows:
        r = _batch_row(b, p, pos[b.id], tagged, openings)
        r["untagged"] = untagged.get(b.id, 0)
        r.update({k: v for k, v in _asset_dict(info.get(b.asset_code)).items() if k != "assetCode"})
        out.append(r)
    return res("Batches", out, 200)


def _unit_row(u, batch=None):
    return {
        "id": u.id, "unitTag": u.unit_tag, "serialNo": u.serial_no, "make": u.make, "modelNo": u.model_no,
        "assetCode": u.asset_code, "batchId": u.batch_id, "batchNo": (batch or u.batch).batch_no,
        "ownerProjectCode": u.owner_project_code, "holderProjectCode": u.holder_project_code,
        "bucket": u.bucket, "isActive": bool(u.is_active), "location": u.location, "condition": u.condition,
        "custodianType": u.custodian_type, "custodianEmployeeId": u.custodian_employee_id,
        "custodianName": u.custodian_name,
        "taggedAt": ts(u.tagged_at),
        "createdTs": u.created_at.isoformat() + "Z" if u.created_at else None,
    }


def _ledger_rows(rows):
    users = {u.id: u.username for u in User.query.filter(
        User.id.in_({r.created_by for r in rows if r.created_by} or {-1})).all()}
    units = {u.id: u.unit_tag for u in AssetUnit.query.filter(
        AssetUnit.id.in_({r.unit_id for r in rows if r.unit_id} or {-1})).all()}
    batch_nos = dict(db.session.query(AssetBatch.id, AssetBatch.batch_no).filter(
        AssetBatch.id.in_({r.batch_id for r in rows} or {-1})).all())
    return [{
        "id": r.id, "txnDate": iso(r.txn_date), "txnType": r.txn_type,
        "txnLabel": TXN_LABELS.get(r.txn_type, r.txn_type.replace("_", " ").title()),
        "assetCode": r.asset_code, "batchId": r.batch_id, "batchNo": batch_nos.get(r.batch_id),
        "unitId": r.unit_id, "unitTag": units.get(r.unit_id), "qty": f(r.qty),
        "fromOwner": r.from_owner, "fromHolder": r.from_holder, "fromBucket": r.from_bucket,
        "toOwner": r.to_owner, "toHolder": r.to_holder, "toBucket": r.to_bucket,
        "refType": r.ref_type, "refId": r.ref_id, "refNo": r.ref_no,
        "isReversal": bool(r.is_reversal), "isReversed": bool(r.is_reversed),
        "reversedEntryId": r.reversed_entry_id, "remarks": r.remarks,
        "createdBy": users.get(r.created_by), "createdAt": ts(r.created_at),
    } for r in rows]


def batch_detail(batch_id):
    b = AssetBatch.query.get(batch_id)
    if not b:
        raise AssetError("Batch not found", 404)
    asset = Asset.query.filter_by(asset_code=b.asset_code).first()
    out = _batch_row(b)
    out.update({k: v for k, v in _asset_dict(asset).items() if k != "assetCode"})
    out["positions"] = [{
        "ownerProjectCode": x.owner_project_code, "holderProjectCode": x.holder_project_code,
        "bucket": x.bucket, "qty": f(x.qty),
    } for x in AssetPosition.query.filter(AssetPosition.batch_id == b.id, AssetPosition.qty > 0)
        .order_by(AssetPosition.id).all()]
    units = AssetUnit.query.filter_by(batch_id=b.id).order_by(AssetUnit.id).all()
    out["units"] = [_unit_row(u, b) for u in units]
    out["untagged"] = sum(1 for u in units if u.is_active and not u.unit_tag)
    out["ledger"] = _ledger_rows(AssetLedger.query.filter_by(batch_id=b.id).order_by(AssetLedger.id).all())
    return res("Batch", out, 200)


def units(args):
    p = (args.get("projectCode") or "").strip() or None
    q = AssetUnit.query
    if args.get("includeInactive") not in ("1", "true"):
        q = q.filter(AssetUnit.is_active.is_(True))
    if p:
        q = q.filter(_project_filter(AssetUnit.owner_project_code, AssetUnit.holder_project_code, p))
    if args.get("assetCode"):
        q = q.filter(AssetUnit.asset_code == args["assetCode"])
    if args.get("batchId"):
        q = q.filter(AssetUnit.batch_id == int(args["batchId"]))
    if args.get("bucket"):
        q = q.filter(AssetUnit.bucket == args["bucket"])
    if args.get("tagged") == "false":
        q = q.filter(AssetUnit.unit_tag.is_(None))
    elif args.get("tagged") == "true":
        q = q.filter(AssetUnit.unit_tag.isnot(None))
    s = (args.get("search") or "").strip()
    if s:
        like = f"%{s}%"
        q = q.filter(or_(AssetUnit.unit_tag.ilike(like), AssetUnit.serial_no.ilike(like)))
    rows = q.order_by(AssetUnit.unit_tag.nullslast(), AssetUnit.id).all()
    return res("Units", [_unit_row(u) for u in rows], 200)


def unit_detail(unit_id):
    u = AssetUnit.query.get(unit_id)
    if not u:
        raise AssetError("Unit not found", 404)
    out = _unit_row(u)
    out.update({k: v for k, v in _asset_dict(Asset.query.filter_by(asset_code=u.asset_code).first()).items()
                if k != "assetCode"})
    out["batch"] = _batch_row(u.batch)
    rows = (AssetLedger.query.filter(or_(AssetLedger.unit_id == u.id,
                                         (AssetLedger.batch_id == u.batch_id) & AssetLedger.unit_id.is_(None)))
            .order_by(AssetLedger.id).all())
    out["ledger"] = _ledger_rows(rows)
    from .maintenance import out_many as maint_out
    from app.models.assetMgmt import AssetCustody, AssetCustodyLine, AssetMaintenance
    out["maintenance"] = maint_out(AssetMaintenance.query.filter_by(unit_id=u.id)
                                   .order_by(AssetMaintenance.id.desc()).all())
    out["custody"] = [{"id": c.id, "custodyNo": c.custody_no, "custodianName": c.custodian_name,
                       "issueDate": c.issue_date.isoformat(), "status": c.status,
                       "returned": float(ln.qty_returned or 0) >= float(ln.qty),
                       "damaged": float(ln.qty_damaged or 0) > 0}
                      for ln, c in (db.session.query(AssetCustodyLine, AssetCustody)
                                    .join(AssetCustody, AssetCustody.id == AssetCustodyLine.custody_id)
                                    .filter(AssetCustodyLine.unit_id == u.id)
                                    .order_by(AssetCustody.id.desc()).all())]
    return res("Unit", out, 200)


def ledger(args):
    p = (args.get("projectCode") or "").strip() or None
    q = AssetLedger.query
    if p:
        q = q.filter(or_(AssetLedger.from_holder == p, AssetLedger.to_holder == p,
                         AssetLedger.from_owner == p, AssetLedger.to_owner == p))
    if args.get("assetCode"):
        q = q.filter(AssetLedger.asset_code == args["assetCode"])
    if args.get("batchId"):
        q = q.filter(AssetLedger.batch_id == int(args["batchId"]))
    if args.get("unitId"):
        q = q.filter(AssetLedger.unit_id == int(args["unitId"]))
    if args.get("includeTags") not in ("1", "true"):
        q = q.filter(AssetLedger.txn_type != "TAG")
    d_from = parse_date(args.get("from"), "from")
    d_to = parse_date(args.get("to"), "to")
    if d_from:
        q = q.filter(AssetLedger.txn_date >= d_from)
    if d_to:
        q = q.filter(AssetLedger.txn_date <= d_to)
    rows = paginate_query(q.order_by(AssetLedger.id.desc()))[0]
    return res("Asset ledger", _ledger_rows(rows), 200)


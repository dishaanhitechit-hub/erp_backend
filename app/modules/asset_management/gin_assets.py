"""GIN ↔ asset register (ASSET_MANAGEMENT_PLAN.md §4.2, §4.5, §4.6, §4.7).

Called from app/modules/resources/gin/service.py:
  apply_header()       create / edit: To Project + expected return date (loan GINs)
  is_asset_row()       a direct Asset Code line (Inter_Project_Loan only)
  add_asset_line()     builds that GinItem (+ gin_item_units)
  mark_po_line()       a PO-based line whose order item is an Asset Code
  check_lines()        whole-document rules after the lines are built
  on_gin_approved()    final approval, same transaction
  undo_gin()           reback after approval / cancel (asset_undo hook)
  gin_blocker_strings  what stops that undo

Legacy pass-through: a PO-based asset line (vendor return / site transfer)
for which the register holds nothing at this project (GRNs from before the
register, not yet backfilled) is issued exactly as before — no asset movement.
"""
from decimal import Decimal, ROUND_HALF_UP

from app.extensions import db
from app.models.asset import Asset
from app.models.assetMgmt import AssetBatch, AssetLedger, AssetUnit, GinItemUnit

from .common import AssetError, d, parse_date, parse_qty, whole
from .loans import (
    allocate, as_date, cancel_loan_of_gin, check_units, free_qty, gin_unit_ids, issue_loan,
    live_loan_of_gin, loan_cancel_blocker,
)
from .positions import Slot, move, reverse_rows, slot
from .registration import is_individual

LOAN = "Inter_Project_Loan"
SITE_TRANSFER = "Site_Transfer_Order"
VENDOR_RETURN = {"Return_to_Vendor", "Chargeable_to_Vendor"}
PO_ASSET_CATEGORIES = {SITE_TRANSFER} | VENDOR_RETURN


def _ids(v):
    if not v:
        return []
    if isinstance(v, (int, str)):
        v = [v]
    try:
        return sorted({int(x) for x in v})
    except (TypeError, ValueError):
        raise AssetError("unitIds must be a list of unit ids")


def _asset(code):
    asset = Asset.query.filter_by(asset_code=code).first()
    if not asset:
        raise AssetError(f"Asset Code {code} not found", 404)
    if (asset.status or "Active") != "Active":
        raise AssetError(f"Asset Code {code} is not active")
    return asset


# ── create / edit ───────────────────────────────────────────────────────────

def apply_header(gin, data):
    if gin.issue_category != LOAN:
        gin.to_project_code, gin.expected_return_date = None, None
        return
    from app.models.project import Project
    to = (data.get("toProjectCode") or gin.to_project_code or "").strip()
    if not to:
        raise AssetError("To Project is required for an inter-project loan")
    if to == gin.project_code:
        raise AssetError("A project cannot lend to itself — pick another To Project")
    proj = Project.query.filter_by(project_code=to).first()
    if not proj:
        raise AssetError(f"Project {to} not found", 404)
    if (proj.status or "").lower() in ("completed", "closed", "inactive"):
        raise AssetError(f"Project {to} is {proj.status} — cannot lend to it")
    gin.to_project_code = to
    if "expectedReturnDate" in data:
        gin.expected_return_date = parse_date(data.get("expectedReturnDate"), "expectedReturnDate")
    erd, gdate = gin.expected_return_date, as_date(parse_date(gin.gin_date, "ginDate")
                                                    if isinstance(gin.gin_date, str) else gin.gin_date)
    if erd and gdate and erd < gdate:
        raise AssetError("Expected return date cannot be before the GIN date")


def is_asset_row(row):
    return bool(row.get("assetCode")) and not row.get("orderItemId")


def check_item_row(gin):
    """Item master lines are allowed on a loan GIN too (item loans, repaid in kind);
    check_lines() makes sure each one names a stock item."""
    return None


def _unit_rows(gi, unit_ids):
    for u in unit_ids:
        db.session.add(GinItemUnit(gin_item_id=gi.id, unit_id=u))


def _check_qty(asset, project, qty, batch_id, unit_ids, order_item_id=None):
    individual = is_individual(asset)
    if individual:
        n = whole(qty, f"{asset.asset_name} ({asset.asset_code})")
        if not unit_ids:
            raise AssetError(f"{asset.asset_code} is tracked unit by unit — pick the units (tags)")
        if n != len(unit_ids):
            raise AssetError(f"{asset.asset_code}: {len(unit_ids)} unit(s) picked for a quantity of {qty:g}")
        check_units(asset, unit_ids, slot(project), batch_id, order_item_id)
        return
    if unit_ids:
        raise AssetError(f"{asset.asset_code} is tracked by quantity — units cannot be picked")
    have = free_qty(asset.asset_code, slot(project), batch_id, order_item_id)
    if qty > have:
        raise AssetError(f"Only {have:g} of {asset.asset_code} free at {project}"
                         f"{' in the chosen batch' if batch_id else ''}; {qty:g} needed", 409)


def add_asset_line(gin, row, line_no, ginl):
    """Direct Asset Code line — Inter_Project_Loan GINs only."""
    from app.models.ginMaster import GinItem
    if gin.issue_category != LOAN:
        raise AssetError(f"Asset Code lines are not allowed on a {(gin.issue_category or '').replace('_', ' ')} GIN"
                         " (asset issue inside a project comes in a later phase)")
    asset = _asset(row.get("assetCode"))
    qty = parse_qty(row.get("issueQty"), f"issueQty on line {line_no}")
    batch_id = int(row["assetBatchId"]) if row.get("assetBatchId") else None
    if batch_id:
        b = AssetBatch.query.get(batch_id)
        if not b or b.asset_code != asset.asset_code or b.is_reversed:
            raise AssetError(f"Line {line_no}: batch is not a batch of {asset.asset_code}")
    unit_ids = _ids(row.get("unitIds"))
    _check_qty(asset, gin.project_code, qty, batch_id, unit_ids)
    rate = _rate(asset, gin.project_code, qty, batch_id, unit_ids)
    gi = GinItem(gin_id=gin.id, ginl=ginl, issue_qty=qty, rate=rate,
                 amount=(qty * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                 is_asset=True, asset_code=asset.asset_code, asset_batch_id=batch_id,
                 stock_location=row.get("stockLocation") or None,
                 item_used_location=row.get("itemUsedLocation"))
    db.session.add(gi)
    db.session.flush()
    _unit_rows(gi, unit_ids)
    return gi


def _weighted(parts):
    """Purchase rate over [(batch, qty)]; batches without a cost are left out."""
    known = [(d(b.unit_cost), d(q)) for b, q in parts if b is not None and b.unit_cost is not None]
    total = sum((q for _, q in known), Decimal(0))
    if total <= 0:
        return Decimal("0")
    return (sum((c * q for c, q in known), Decimal(0)) / total).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _rate(asset, project, qty, batch_id=None, unit_ids=None, order_item_id=None):
    """Rate of the batches this line will take (picked units / batch, else oldest first)."""
    return _weighted([(b, q) for b, q, _ in
                      allocate(asset, slot(project), qty, batch_id, unit_ids, order_item_id)])


def _set_rate(gi, rate):
    gi.rate = rate
    gi.amount = (d(gi.issue_qty) * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _taken(gi):
    """[(batch, qty, [unit ids])] an approved GIN line really moved (from the asset ledger)."""
    rows = (AssetLedger.query.filter_by(ref_type="GIN", ref_id=gi.gin_id, ref_line_id=gi.id,
                                        is_reversal=False, is_reversed=False).order_by(AssetLedger.id).all())
    out = {}
    for r in rows:
        qty, units = out.setdefault(r.batch_id, [Decimal(0), []])
        out[r.batch_id][0] = qty + d(r.qty)
        if r.unit_id:
            units.append(r.unit_id)
    batches = {b.id: b for b in AssetBatch.query.filter(AssetBatch.id.in_(out or [-1])).all()}
    return [(batches[k], q, u) for k, (q, u) in out.items()]


def _line_batches(gin, gi, asset, unit_ids):
    """(batches, planned): what the line took, or — before approval — what it would take now."""
    taken = _taken(gi)
    if taken:
        return taken, False
    if asset is None or gin.workflow_status in ("Approved", "Rejected", "Cancelled"):
        return [], False
    oi = gi.order_item_id if gin.issue_category in VENDOR_RETURN else None
    try:
        return allocate(asset, slot(gin.project_code), gi.issue_qty, gi.asset_batch_id, unit_ids, oi), True
    except AssetError:
        return [], True               # stock moved on since the draft; approval says so


def _registered_here(asset_code, project, order_item_id=None):
    """Anything of this code (order item) ever registered at / held by this project?"""
    from app.models.assetMgmt import AssetPosition
    q = (db.session.query(AssetPosition.id).join(AssetBatch, AssetBatch.id == AssetPosition.batch_id)
         .filter(AssetPosition.asset_code == asset_code, AssetPosition.owner_project_code == project,
                 AssetBatch.is_reversed.is_(False)))
    if order_item_id:
        q = q.filter(AssetBatch.order_item_id == order_item_id)
    return q.first() is not None


def register_covers(gin, order_item):
    """PO-based asset line whose quantity the register knows at this project."""
    if order_item is None or not getattr(order_item, "is_asset", False) or not order_item.asset_code:
        return False
    if gin.issue_category not in PO_ASSET_CATEGORIES:
        return False
    oi_filter = order_item.id if gin.issue_category in VENDOR_RETURN else None
    return _registered_here(order_item.asset_code, gin.project_code, oi_filter)


def mark_po_line(gin, gi, order_item, row):
    """PO-based GIN line on an asset order item → asset line (vendor return / site transfer)."""
    if order_item is None or not getattr(order_item, "is_asset", False) or not order_item.asset_code:
        return
    if gin.issue_category not in PO_ASSET_CATEGORIES:
        raise AssetError(f"Asset Code {order_item.asset_code} cannot go on a "
                         f"{(gin.issue_category or '').replace('_', ' ')} GIN")
    asset = _asset(order_item.asset_code)
    oi_filter = order_item.id if gin.issue_category in VENDOR_RETURN else None
    gi.is_asset, gi.asset_code = True, asset.asset_code
    if not _registered_here(asset.asset_code, gin.project_code, oi_filter):
        return                                       # legacy: not in the register — plain issue
    batch_id = int(row["assetBatchId"]) if row.get("assetBatchId") else None
    unit_ids = _ids(row.get("unitIds"))
    if is_individual(asset) and not unit_ids:
        # PO grid has no tag picker: oldest free tagged units of this code (order item)
        n = whole(d(gi.issue_qty), f"{asset.asset_name} ({asset.asset_code})")
        q = (AssetUnit.query.filter_by(asset_code=asset.asset_code, owner_project_code=gin.project_code,
                                       holder_project_code=gin.project_code, bucket="AVAILABLE", is_active=True)
             .filter(AssetUnit.unit_tag.isnot(None)))
        if batch_id:
            q = q.filter(AssetUnit.batch_id == batch_id)
        if oi_filter:
            q = q.join(AssetBatch, AssetBatch.id == AssetUnit.batch_id).filter(AssetBatch.order_item_id == oi_filter)
        unit_ids = [u.id for u in q.order_by(AssetUnit.id).limit(n).all()]
    _check_qty(asset, gin.project_code, d(gi.issue_qty), batch_id, unit_ids, oi_filter)
    gi.asset_batch_id = batch_id
    # assets are not in the stock ledger: the line shows its batch's own purchase rate
    _set_rate(gi, _rate(asset, gin.project_code, d(gi.issue_qty), batch_id, unit_ids, oi_filter))
    db.session.flush()
    _unit_rows(gi, unit_ids)


def check_lines(gin):
    from app.models.ginMaster import GinItem
    db.session.flush()
    items = GinItem.query.filter_by(gin_id=gin.id).all()
    if gin.issue_category == LOAN:
        for gi in items:
            if not gi.is_asset and (not gi.item_id or gi.order_item_id):
                raise AssetError("A loan GIN line is either an Asset Code or a stock item (pick the item)")
        if not gin.to_project_code:
            raise AssetError("To Project is required for an inter-project loan")
    seen = set()
    for gi in items:
        for u in gin_unit_ids(gi.id):
            if u in seen:
                raise AssetError("The same unit is picked on two lines")
            seen.add(u)
    # several lines drawing on the same free quantity
    need = {}
    for gi in items:
        if gi.is_asset and not gin_unit_ids(gi.id) and gin.issue_category == LOAN:
            need.setdefault((gi.asset_code, gi.asset_batch_id), Decimal(0))
            need[(gi.asset_code, gi.asset_batch_id)] += d(gi.issue_qty)
    for (code, batch_id), q in need.items():
        have = free_qty(code, slot(gin.project_code), batch_id)
        if q > have:
            raise AssetError(f"Only {have:g} of {code} free at {gin.project_code}; lines ask for {q:g}", 409)


def clear_units(gin_id):
    from app.models.ginMaster import GinItem
    ids = [r.id for r in GinItem.query.filter_by(gin_id=gin_id).all()]
    if ids:
        GinItemUnit.query.filter(GinItemUnit.gin_item_id.in_(ids)).delete(synchronize_session=False)
        db.session.flush()


# ── final approval ──────────────────────────────────────────────────────────

def on_gin_approved(gin, user_id=None):
    out = _move_assets(gin, user_id)
    _reprice(gin)
    return out


def _reprice(gin):
    """The rate of an "oldest first" line follows the batches really taken."""
    for gi in gin.items:
        if gi.is_asset and gi.asset_code:
            taken = [(b, q) for b, q, _ in _taken(gi)]
            if taken:
                _set_rate(gi, _weighted(taken))


def _move_assets(gin, user_id=None):
    lines = [gi for gi in gin.items if gi.is_asset and gi.asset_code]
    if gin.issue_category == LOAN:
        items = [gi for gi in gin.items if not gi.is_asset and gi.item_id]
        if not lines and not items:
            raise AssetError("An inter-project loan GIN needs Asset Code or item lines")
        return issue_loan(gin, lines + items, user_id)
    if gin.issue_category == SITE_TRANSFER and lines:
        return _transfer_out(gin, lines, user_id)
    if gin.issue_category in VENDOR_RETURN and lines:
        return _vendor_return(gin, lines, user_id)
    return None


def transfer_destination(gin):
    order = gin.order
    if order is None:
        return None
    if order.project_code == gin.project_code:
        return order.transfer_project_site
    return order.project_code


def _transfer_out(gin, lines, user_id):
    dest = transfer_destination(gin)
    if not dest or dest == gin.project_code:
        raise AssetError("Site transfer GIN: the receiving project could not be found on its order")
    a = gin.project_code
    for gi in sorted(lines, key=lambda x: x.id):
        if not _registered_here(gi.asset_code, a):
            continue
        asset = _asset(gi.asset_code)
        for batch, q, uids in allocate(asset, slot(a), gi.issue_qty, gi.asset_batch_id, gin_unit_ids(gi.id)):
            move(batch, q, txn_type="SITE_TRANSFER_OUT", ref_type="GIN", ref_id=gin.id, ref_line_id=gi.id,
                 ref_no=f"GIN {gin.gin_no}", src=slot(a), dst=Slot(a, dest, "IN_TRANSIT"), unit_ids=uids,
                 txn_date=as_date(gin.gin_date), user_id=user_id, approved_by=user_id,
                 remarks=f"Site transfer to {dest}")


def _vendor_return(gin, lines, user_id):
    a = gin.project_code
    for gi in sorted(lines, key=lambda x: x.id):
        if not _registered_here(gi.asset_code, a, gi.order_item_id):
            continue
        asset = _asset(gi.asset_code)
        for batch, q, uids in allocate(asset, slot(a), gi.issue_qty, gi.asset_batch_id, gin_unit_ids(gi.id),
                                       order_item_id=gi.order_item_id):
            move(batch, q, txn_type="VENDOR_RETURN", ref_type="GIN", ref_id=gin.id, ref_line_id=gi.id,
                 ref_no=f"GIN {gin.gin_no}", src=slot(a), dst=None, unit_ids=uids,
                 txn_date=as_date(gin.gin_date), user_id=user_id, approved_by=user_id,
                 remarks=(gin.issue_category or "").replace("_", " "))


def on_transfer_grn_approved(grn, user_id=None):
    """Receiving GRN of a site transfer: in-transit quantity sent on GINs of the
    same order changes owner to this project (no new batch, §4.5)."""
    from app.models.ginMaster import GinMaster
    from .registration import asset_code_of
    dest = grn.project_code
    gin_ids = [g.id for g in GinMaster.query.filter_by(order_id=grn.order_id, workflow_status="Approved").all()]
    if not gin_ids:
        return
    for gi in sorted(grn.items, key=lambda x: x.id):
        code = asset_code_of(gi, gi.order_item)
        qty = d(gi.current_received_qty)
        if not code or qty <= 0:
            continue
        sent = (AssetLedger.query.filter(AssetLedger.ref_type == "GIN", AssetLedger.ref_id.in_(gin_ids),
                                         AssetLedger.txn_type == "SITE_TRANSFER_OUT",
                                         AssetLedger.asset_code == code, AssetLedger.to_holder == dest,
                                         AssetLedger.is_reversed.is_(False), AssetLedger.is_reversal.is_(False))
                .order_by(AssetLedger.id).all())
        left = qty
        for (batch_id, owner) in dict.fromkeys((r.batch_id, r.from_owner) for r in sent):
            if left <= 0:
                break
            src = Slot(owner, dest, "IN_TRANSIT")
            batch = AssetBatch.query.get(batch_id)
            from app.models.assetMgmt import AssetPosition
            pos = AssetPosition.query.filter_by(batch_id=batch_id, owner_project_code=owner,
                                                holder_project_code=dest, bucket="IN_TRANSIT").first()
            have = d(pos.qty) if pos else Decimal(0)
            take = min(left, have)
            if take <= 0:
                continue
            uids = None
            if is_individual(_asset(code)):
                take = Decimal(int(take))
                uids = [u.id for u in AssetUnit.query.filter_by(
                    batch_id=batch_id, owner_project_code=owner, holder_project_code=dest,
                    bucket="IN_TRANSIT", is_active=True).order_by(AssetUnit.id).limit(int(take)).all()]
                if not uids:
                    continue
                take = Decimal(len(uids))
            move(batch, take, txn_type="SITE_TRANSFER_IN", ref_type="GRN", ref_id=grn.id, ref_line_id=gi.id,
                 ref_no=f"GRN {grn.grn_no}", src=src, dst=slot(dest), unit_ids=uids,
                 txn_date=as_date(grn.grn_date), user_id=user_id, approved_by=user_id, require_tagged=False,
                 remarks=f"Site transfer from {owner}")
            left -= take


# ── reback / cancel ─────────────────────────────────────────────────────────

def gin_blockers(gin):
    out = []
    loan = live_loan_of_gin(gin.id)
    if loan:
        b = loan_cancel_blocker(loan)
        if b:
            out.append(f"Asset Loan {loan.loan_no} (received — use a Loan Return)")
    # site transfer already received at the destination
    rows = AssetLedger.query.filter_by(ref_type="GIN", ref_id=gin.id, txn_type="SITE_TRANSFER_OUT",
                                       is_reversal=False, is_reversed=False).all()
    if rows:
        from app.models.assetMgmt import AssetPosition
        for r in rows:
            pos = AssetPosition.query.filter_by(batch_id=r.batch_id, owner_project_code=r.to_owner,
                                                holder_project_code=r.to_holder, bucket="IN_TRANSIT").first()
            if not pos or d(pos.qty) < d(r.qty):
                out.append(f"Asset site transfer received at {r.to_holder}")
                break
    return list(dict.fromkeys(out))


def gin_blocker_strings(record):
    return gin_blockers(record)


def gin_blocker_dicts(gin_id):
    from app.models.ginMaster import GinMaster
    gin = GinMaster.query.get(gin_id)
    if not gin:
        return []
    return [{"doc_no": s, "module_code": "ASSET", "label": "Asset", "record_id": None} for s in gin_blockers(gin)]


def undo_gin(record, user_id=None, remarks=None):
    """GIN reback after approval / cancel: loan cancelled (only before receipt),
    transfer / vendor-return / backfill-issue quantity given back."""
    blockers = gin_blockers(record)
    if blockers:
        raise AssetError("Assets of this GIN moved on: " + ", ".join(blockers), 409)
    cancel_loan_of_gin(record, user_id, remarks)
    rows = AssetLedger.query.filter_by(ref_type="GIN", ref_id=record.id, is_reversal=False, is_reversed=False).all()
    if rows:
        reverse_rows(rows, user_id, remarks or f"GIN {record.gin_no} undone")


def gin_extras(gin):
    """Asset fields for GIN details."""
    from .loans import live_loan_of_gin as _live
    loan = _live(gin.id)
    return {
        "toProjectCode": gin.to_project_code,
        "toProjectName": gin.to_project.project_name if gin.to_project else None,
        "expectedReturnDate": gin.expected_return_date.isoformat() if gin.expected_return_date else None,
        "loanId": loan.id if loan else None, "loanNo": loan.loan_no if loan else None,
        "loanStatus": loan.status if loan else None,
    }


def gin_item_extras(gi, gin=None):
    if not gi.is_asset:
        return {"isAsset": False}
    if gin is None:
        from app.models.ginMaster import GinMaster
        gin = GinMaster.query.get(gi.gin_id)
    asset = Asset.query.filter_by(asset_code=gi.asset_code).first()
    units = (AssetUnit.query.join(GinItemUnit, GinItemUnit.unit_id == AssetUnit.id)
             .filter(GinItemUnit.gin_item_id == gi.id).order_by(AssetUnit.id).all())
    batch = AssetBatch.query.get(gi.asset_batch_id) if gi.asset_batch_id else None
    batches, planned = _line_batches(gin, gi, asset, [u.id for u in units])
    return {
        "isAsset": True, "assetCode": gi.asset_code, "assetName": asset.asset_name if asset else None,
        "assetUnit": asset.unit.unit_name if asset and asset.unit else None,
        "trackingMode": (asset.tracking_mode or "BATCH") if asset else None,
        "assetBatchId": gi.asset_batch_id, "assetBatchNo": batch.batch_no if batch else None,
        "unitIds": [u.id for u in units],
        "units": [{"id": u.id, "unitTag": u.unit_tag, "serialNo": u.serial_no} for u in units],
        "batches": [{"batchId": b.id, "batchNo": b.batch_no, "supplierBatchNo": b.supplier_batch_no,
                     "qty": float(q), "unitCost": float(b.unit_cost) if b.unit_cost is not None else None}
                    for b, q, _ in batches],
        "batchesPlanned": planned,
    }

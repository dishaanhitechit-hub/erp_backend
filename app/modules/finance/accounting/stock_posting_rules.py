"""
Stock posting rules for GRN and GIN — perpetual inventory system.

Supports two modes controlled by perpetual_inventory_config:

LEGACY (before cutoff / when disabled):
  GRN GL  → no-op (accounting deferred to Purchase Bill)
  GIN GL  → no-op (PB already posted full expense)
  PB GL   → Dr item.cc_code / Cr Vendor (direct expense)

PERPETUAL (on or after cutoff):
  GRN GL  → Dr SIH (Stock-in-Hand asset) / Cr GRNC (GRN Clearing)
  GIN GL  → Dr item.cc_code (PL Expense) / Cr SIH (reduce stock asset)
            (Project_Consumption; vendor returns Dr Vendor / Cr SIH)
  PB GL   → Dr GRNC / Cr Vendor

System CCs (must exist before enabling perpetual):
  SIH  — Stock-in-Hand BS asset. GRN Dr / GIN Cr. Net = current stock value.
  GRNC — GRN Clearing BS liability. GRN Cr / PB Dr. Net should ~0 when matched.

Both modes are CATEGORY-AWARE — non-purchase GRN/GIN categories get correct
GL treatment regardless of the perpetual flag.

Stock ledger entries (post_grn_stock, post_gin_stock) are category-aware:
  - Customer_Supply_Order and Returnable_Inventory GRNs enter stock at zero
    cost (the material is not ours), and leave at zero cost
  - Site_Transfer_Order GINs tag entries as transfers (no P&L)
"""

from decimal import Decimal

from app.models.orderMaster import OrderItem

from .perpetual_inventory_config import (
    is_perpetual_active,
    GRNC_CC_CODE,
    SIH_CC_CODE,
    GIN_EXPENSE_CATEGORIES,
    GIN_VENDOR_RETURN_CATEGORIES,
    GIN_STOCK_TRANSFER_CATEGORIES,
    GIN_CUSTOMER_RETURN_CATEGORIES,
    GRN_PURCHASE_CATEGORIES,
    GRN_TRANSFER_CATEGORIES,
    GRN_CUSTOMER_SUPPLY_CATEGORIES,
    GRN_NOT_OUR_COST_CATEGORIES,
)


def _d(val):
    if val is None:
        return Decimal("0")
    return Decimal(str(val))


def _resolve_cc_id(cc_code_str):
    if not cc_code_str:
        return None, None
    from app.models.cc_code import CCCode
    cc = CCCode.query.filter(CCCode.cc_code == cc_code_str.upper().strip()).first()
    return (cc.id if cc else None), cc_code_str.upper().strip()


def _asset_code_of(*rows):
    """Asset Code of the first row (GRN / order line) that is an asset line, else None."""
    for row in rows:
        if row is not None and getattr(row, "is_asset", False) and getattr(row, "asset_code", None):
            return row.asset_code
    return None


def _asset_cc(asset_code_str):
    """CC of an Asset Code (its Fixed-Asset CC), else DRMC."""
    from app.models.asset import Asset
    from app.models.cc_code import CCCode
    asset = Asset.query.filter_by(asset_code=asset_code_str).first()
    if asset and asset.cc_code_id:
        cc = CCCode.query.get(asset.cc_code_id)
        if cc:
            return cc.id, cc.cc_code
    return _resolve_cc_id("DRMC")


def _item_cc(item_code_str, cc_map=None, asset_code=None):
    """Resolve CC from Item master's cc_code_id. Returns (cc_id, cc_code_str).
    When cc_map is provided (from _build_item_cc_map), uses it for O(1) lookup.

    An asset line (asset_code given) is charged to its Asset Code's CC — the
    Fixed-Asset CC it is capitalised under. Before Dec 2026 such lines fell
    through to DRMC; postings made then are left as they are."""
    if asset_code:
        hit = cc_map.get(("asset", asset_code)) if cc_map is not None else None
        return hit or _asset_cc(asset_code)
    if cc_map is not None:
        return cc_map.get(item_code_str) or _resolve_cc_id("DRMC")
    if not item_code_str:
        return _resolve_cc_id("DRMC")
    from app.models.item import Item
    item = Item.query.filter_by(item_code=item_code_str).first()
    if item and item.cc_code_id:
        from app.models.cc_code import CCCode
        cc = CCCode.query.get(item.cc_code_id)
        if cc:
            return cc.id, cc.cc_code
    return _resolve_cc_id("DRMC")


def _build_item_cc_map(item_codes, asset_codes=None):
    """Batch-load Item → CCCode mapping. Returns {item_code: (cc_id, cc_code)}.
    Asset Codes (asset_codes) are added under the key ("asset", asset_code) so
    they never collide with an item code of the same text."""
    item_codes = {c for c in (item_codes or ()) if c}
    asset_codes = {c for c in (asset_codes or ()) if c}
    if not item_codes and not asset_codes:
        return {}
    from app.models.item import Item
    from app.models.asset import Asset
    from app.models.cc_code import CCCode
    items = Item.query.filter(Item.item_code.in_(list(item_codes))).all() if item_codes else []
    assets = Asset.query.filter(Asset.asset_code.in_(list(asset_codes))).all() if asset_codes else []
    cc_ids = {i.cc_code_id for i in items if i.cc_code_id} | {a.cc_code_id for a in assets if a.cc_code_id}
    cc_objs = {cc.id: cc for cc in CCCode.query.filter(CCCode.id.in_(list(cc_ids))).all()} if cc_ids else {}
    result = {}
    for i in items:
        cc = cc_objs.get(i.cc_code_id)
        if cc:
            result[i.item_code] = (cc.id, cc.cc_code)
    for a in assets:
        cc = cc_objs.get(a.cc_code_id)
        if cc:
            result[("asset", a.asset_code)] = (cc.id, cc.cc_code)
    return result


# ─────────────────────────────────────────────────────────────────
# GRN posting rule (accounting entries)
# ─────────────────────────────────────────────────────────────────

def post_grn_accounting(source_id):
    """
    GRN accounting — the goods-received accrual.

    Only purchase receipts (Purchases_Order / With_Out_Purchases_Order) carry
    a cost: a vendor will bill them. Site transfers, customer-supplied
    material, returnable inventory and loan returns have no purchase cost and
    no vendor bill, so they post no GL (stock ledger only).

    on_receipt (current):  Dr item CC (material cost of the project; a
                           fixed-asset item CC is capitalised) / Cr GRNC
    on_issue (perpetual):  Dr STIH / Cr GRNC
    Rate = order rate x received qty (what the Purchase Bill will clear).
    """
    from app.models.grnMaster import GrnMaster
    from .perpetual_inventory_config import material_cost_on_receipt, normalise_category

    grn = GrnMaster.query.get(source_id)
    if not grn:
        from .posting_engine import PostingError
        raise PostingError(f"GRN {source_id} not found")

    category = normalise_category(grn.received_category)
    if category in GRN_TRANSFER_CATEGORIES:
        from .perpetual_inventory_config import material_cost_on_receipt as _mcr
        return _grn_site_transfer_in(grn) if _mcr() else (None, [])
    if category not in GRN_PURCHASE_CATEGORIES:
        return None, []

    on_receipt = material_cost_on_receipt()
    if not on_receipt and not is_perpetual_active(grn.grn_date):
        return None, []

    grnc_cc_id, grnc_cc_code = _resolve_cc_id(GRNC_CC_CODE)
    if grnc_cc_id is None:
        from .posting_engine import PostingError
        raise PostingError(f"GRN Clearing CC '{GRNC_CC_CODE}' not found in cc_codes master.")
    sih_cc_id, sih_cc_code = (None, None)
    if not on_receipt:
        sih_cc_id, sih_cc_code = _resolve_cc_id(SIH_CC_CODE)
        if sih_cc_id is None:
            from .posting_engine import PostingError
            raise PostingError(f"Stock-in-Hand CC '{SIH_CC_CODE}' not found in cc_codes master.")

    oi_ids = [item.order_item_id for item in grn.items if item.order_item_id]
    oi_map = {}
    if oi_ids:
        for oi in OrderItem.query.filter(OrderItem.id.in_(oi_ids)).all():
            oi_map[oi.id] = oi
    codes = {item.item_code or (oi_map[item.order_item_id].item_code if item.order_item_id in oi_map else None)
             for item in grn.items}
    asset_codes = {_asset_code_of(item, oi_map.get(item.order_item_id)) for item in grn.items}
    cc_map = _build_item_cc_map(codes, asset_codes)

    lines = []
    total = Decimal("0")

    for item in grn.items:
        qty = _d(item.current_received_qty)
        if qty <= 0:
            continue

        rate = Decimal("0")
        item_code = item.item_code
        item_name = item.item.item_name if item.item else None
        oi = oi_map.get(item.order_item_id)
        if oi:
            rate = _d(oi.rate)
            if not item_code:
                item_code = oi.item_code
        asset_code = _asset_code_of(item, oi)

        amt = (qty * rate).quantize(Decimal("0.01"))
        if amt <= 0:
            continue

        if on_receipt:
            dr_cc_id, dr_cc_code = _item_cc(item_code, cc_map, asset_code=asset_code)
            if dr_cc_id is None:
                from .posting_engine import PostingError
                raise PostingError(f"GRN {grn.grn_no}: item {item_code or asset_code} has no CC code and DRMC is missing")
        else:
            dr_cc_id, dr_cc_code = sih_cc_id, sih_cc_code

        item_code = item_code or asset_code
        item_label = f"{item_code} {item_name}" if item_name else (item_code or "")
        lines.append({
            "account_type": "CC",
            "cc_id": dr_cc_id,
            "dr_cr": "Dr",
            "amount": amt,
            "project_code": grn.project_code,
            "cost_centre_code": dr_cc_code,
            "source_line_id": item.id,
            "narration": (f"Material received at site: {item_label} qty={qty}" if on_receipt
                          else f"GRN stock-in: {item_label} qty={qty}"),
        })
        total += amt

    if total > 0:
        lines.append({
            "account_type": "CC",
            "cc_id": grnc_cc_id,
            "dr_cr": "Cr",
            "amount": total,
            "project_code": grn.project_code,
            "cost_centre_code": grnc_cc_code,
            "narration": f"Goods received, not yet billed: GRN {grn.grn_no}",
        })

    if not lines:
        return None, []

    header = {
        "posting_date": grn.grn_date,
        "voucher_no": grn.grn_no,
        "project_code": grn.project_code,
        "remarks": None,
    }
    return header, lines


# ─────────────────────────────────────────────────────────────────
# GIN posting rule (accounting entries)
# ─────────────────────────────────────────────────────────────────

def post_gin_accounting(source_id):
    """
    GIN accounting entries — category-aware with perpetual inventory support.

    Legacy mode (perpetual OFF or before cutoff):
      No GL entries. PB already posted the expense directly.

    Perpetual mode (perpetual ON and on/after cutoff):
      Project_Consumption:
        Dr item.cc_code (PL Expense) / Cr SIH (reduce stock asset)
      Return_to_Vendor / Chargeable_to_Vendor:
        Dr Vendor payable / Cr SIH (reduce stock asset)
      Site_Transfer_Order:
        No GL posting (stock-to-stock, handled by stock ledger only)
      Return_to_Customer:
        No GL posting (reverses a zero-cost Customer_Supply GRN)
      Returnable_Inventory / Loan_to_Others:
        Dr item.cc_code (BS Returnable/Loan asset) / Cr SIH (reduce stock)
    """
    from app.models.ginMaster import GinMaster
    from app.models.item import Item
    from app.models.stockLedger import StockLedger
    from .stock_ledger_service import (
        get_gin_item_rate, stock_ledger_key, stock_ledger_item_code,
    )

    gin = GinMaster.query.get(source_id)
    if not gin:
        from .posting_engine import PostingError
        raise PostingError(f"GIN {source_id} not found")

    from .perpetual_inventory_config import material_cost_on_receipt

    category = (gin.issue_category or "").strip()
    if category == "Inter_Project_Loan":
        # item lines lent to another project: Dr ITRC / Cr item CC (asset lines: no GL)
        from app.modules.asset_management.item_loans import gin_loan_out
        return gin_loan_out(gin)
    # on_receipt: material was costed to the project when received, so an
    # issue only moves quantity (stock ledger). Only a return to the vendor
    # changes money: it reverses that cost (handled by the legacy branch).
    perpetual = is_perpetual_active(gin.gin_date) and not material_cost_on_receipt()

    if not perpetual:
        # Cost on receipt — an issue only moves quantity, except:
        if category == "Return_to_Vendor":
            return _gin_return_before_billing(gin)
        if category in GIN_STOCK_TRANSFER_CATEGORIES:
            return _gin_site_transfer_out(gin)
        # Chargeable to vendor (recovered through a Debit Note / bill
        # deduction), consumption, returnable / loan, customer return:
        # no GL — the cost was booked at receipt.
        return None, []

    # Perpetual: site transfers and customer returns have no GL impact
    if category in GIN_STOCK_TRANSFER_CATEGORIES or category in GIN_CUSTOMER_RETURN_CATEGORIES:
        return None, []

    # Batch-load OrderItems for PO-based lines
    oi_ids = [item.order_item_id for item in gin.items if item.order_item_id]
    oi_map = {}
    if oi_ids:
        for oi in OrderItem.query.filter(OrderItem.id.in_(oi_ids)).all():
            oi_map[oi.id] = oi

    # Batch-load Items for stock-based lines
    direct_item_ids = [item.item_id for item in gin.items if item.item_id and not item.order_item_id]
    item_map = {}
    if direct_item_ids:
        for it in Item.query.filter(Item.id.in_(direct_item_ids)).all():
            item_map[it.id] = it

    # Resolve each line's stock position and item code once.
    #   key       — the stock_ledger item_id (order_item_id for PO stock, else
    #               the master item id; must match what the GRN posted)
    #   item_code — from the order item, else from the stock position itself
    #               (a stock-based line's item_id can be an order_item_id, so
    #               items.id is not a reliable way to find the item master)
    resolved = {}
    for item in gin.items:
        if not (item.order_item_id or item.item_id):
            continue
        key = stock_ledger_key(item.order_item_id, item.item_id)
        item_name = None
        if item.order_item_id:
            oi = oi_map.get(item.order_item_id)
            item_code = oi.item_code if oi else None
        else:
            it_obj = item_map.get(item.item_id)
            item_code = stock_ledger_item_code(key, gin.project_code) or (it_obj.item_code if it_obj else None)
            if it_obj and it_obj.item_code == item_code:
                item_name = it_obj.item_name
        resolved[item.id] = (key, item_code, item_name)

    all_item_codes = {code for _, code, _ in resolved.values() if code}
    # GIN lines carry no asset fields — an asset line is a PO line of an asset
    asset_of = {item.id: _asset_code_of(oi_map.get(item.order_item_id)) for item in gin.items}
    cc_map = _build_item_cc_map(all_item_codes, asset_of.values())

    # The GL value of an issue must equal its stock-ledger value, otherwise
    # STIH drifts from the stock ledger. Use the stock-out entry when the GIN
    # already posted one (it is posted on submit); else today's WAC.
    stock_out = {
        sl.source_line_id: abs(_d(sl.amount))
        for sl in StockLedger.query.filter_by(
            source_type="gin", source_id=gin.id, is_reversal=False
        ).all()
    }

    # Resolve SIH CC for perpetual mode (Cr side of all GIN entries)
    sih_cc_id, sih_cc_code = None, None
    if perpetual:
        sih_cc_id, sih_cc_code = _resolve_cc_id(SIH_CC_CODE)
        if sih_cc_id is None:
            from .posting_engine import PostingError
            raise PostingError(
                f"Stock-in-Hand CC '{SIH_CC_CODE}' not found in cc_codes master. "
                "Create it before enabling perpetual inventory."
            )

    lines = []
    vendor_total = Decimal("0")

    for item in gin.items:
        qty = _d(item.issue_qty)
        if qty <= 0:
            continue

        if item.id not in resolved:
            continue
        resolved_item_id, item_code, item_name = resolved[item.id]
        item_label = f"{item_code} {item_name}" if item_name else (item_code or "")

        if item.id in stock_out:
            amt = stock_out[item.id].quantize(Decimal("0.01"))
        else:
            rate = get_gin_item_rate(
                item_id=resolved_item_id,
                project_code=gin.project_code,
                location_id=item.stock_location,
            )
            amt = (qty * rate).quantize(Decimal("0.01"))
        if amt <= 0:
            continue

        cc_id, cc_code = _item_cc(item_code, cc_map, asset_code=asset_of.get(item.id))

        if not perpetual:
            # Legacy direct-expense model: PB already posted the expense.
            # GIN only records stock movement in the stock ledger — no GL needed.
            # Vendor returns still need GL even in legacy (reduce payable).
            if category in GIN_VENDOR_RETURN_CATEGORIES:
                lines.append({
                    "account_type": "CC",
                    "cc_id": cc_id,
                    "dr_cr": "Cr",
                    "amount": amt,
                    "project_code": gin.project_code,
                    "cost_centre_code": cc_code,
                    "source_line_id": item.id,
                    "narration": f"Stock returned to vendor: {item_label} qty={qty}",
                })
                vendor_total += amt
            # else: no GL in legacy mode
        elif category in GIN_VENDOR_RETURN_CATEGORIES:
            # Perpetual vendor return: Dr Vendor / Cr SIH (reduce stock asset)
            lines.append({
                "account_type": "CC",
                "cc_id": sih_cc_id,
                "dr_cr": "Cr",
                "amount": amt,
                "project_code": gin.project_code,
                "cost_centre_code": sih_cc_code,
                "source_line_id": item.id,
                "narration": f"Stock returned to vendor: {item_label} qty={qty}",
            })
            vendor_total += amt
        elif category in GIN_EXPENSE_CATEGORIES or not category:
            # Perpetual Project_Consumption (or unset category — default expense):
            # Dr item.cc (PL expense) / Cr SIH (reduce stock asset)
            lines.append({
                "account_type": "CC",
                "cc_id": cc_id,
                "dr_cr": "Dr",
                "amount": amt,
                "project_code": gin.project_code,
                "cost_centre_code": cc_code,
                "source_line_id": item.id,
                "narration": f"GIN expense: {item_label} qty={qty}",
            })
            lines.append({
                "account_type": "CC",
                "cc_id": sih_cc_id,
                "dr_cr": "Cr",
                "amount": amt,
                "project_code": gin.project_code,
                "cost_centre_code": sih_cc_code,
                "source_line_id": item.id,
                "narration": f"Stock issued: {item_label} qty={qty}",
            })
        else:
            # Returnable_Inventory, Loan_to_Others: BS-to-BS movement
            # Dr item.cc (destination asset) / Cr SIH (reduce stock asset)
            lines.append({
                "account_type": "CC",
                "cc_id": cc_id,
                "dr_cr": "Dr",
                "amount": amt,
                "project_code": gin.project_code,
                "cost_centre_code": cc_code,
                "source_line_id": item.id,
                "narration": f"GIN {category}: {item_label} qty={qty}",
            })
            lines.append({
                "account_type": "CC",
                "cc_id": sih_cc_id,
                "dr_cr": "Cr",
                "amount": amt,
                "project_code": gin.project_code,
                "cost_centre_code": sih_cc_code,
                "source_line_id": item.id,
                "narration": f"Stock issued ({category}): {item_label} qty={qty}",
            })

    # Vendor return: aggregate Dr Vendor line
    if vendor_total > 0:
        if not gin.vendor_id:
            from .posting_engine import PostingError
            raise PostingError(
                f"GIN {gin.gin_no}: vendor return category '{category}' "
                f"requires a vendor but vendor_id is missing"
            )
        lines.append({
            "account_type": "Vendor",
            "vendor_id": gin.vendor_id,
            "dr_cr": "Dr",
            "amount": vendor_total,
            "project_code": gin.project_code,
            "narration": f"Vendor return: GIN {gin.gin_no}",
        })

    if not lines:
        return None, []

    header = {
        "posting_date": gin.gin_date,
        "voucher_no": gin.gin_no,
        "project_code": gin.project_code,
        "remarks": None,
    }
    return header, lines


# ─────────────────────────────────────────────────────────────────
# Cost-on-receipt adjustments: vendor returns before billing and
# inter-project site transfers
# ─────────────────────────────────────────────────────────────────

ITRC_CC_CODE = "ITRC"   # Inter-project Transfer Clearing (system, BS)


def _cc(code):
    cc_id, cc_code = _resolve_cc_id(code)
    return cc_id, cc_code


def _line(cc_id, cc_code, dr_cr, amount, project_code, narration, source_line_id=None):
    return {"account_type": "CC", "cc_id": cc_id, "dr_cr": dr_cr, "amount": amount,
            "project_code": project_code, "cost_centre_code": cc_code,
            "source_line_id": source_line_id, "narration": narration}


def _header(doc_date, doc_no, project_code):
    return {"posting_date": doc_date, "voucher_no": doc_no, "project_code": project_code, "remarks": None}


def _gin_return_before_billing(gin):
    """
    Return to Vendor. The GRN already booked the cost (Dr cost / Cr GRNC).
    For the qty the vendor has NOT billed — received − billed − earlier
    returns of the same order item — reverse that accrual at the order rate:
        Dr GRNC / Cr item cost CC
    Qty returned after billing posts nothing: the vendor's Debit Note
    (Dr Vendor / Cr cost + GST) reduces it, so it is never reduced twice.
    """
    from app.extensions import db
    from sqlalchemy import func
    from app.models.grnMaster import GrnMaster, GrnItem
    from app.models.ginMaster import GinMaster, GinItem
    from app.models.brbMaster import BrbMaster, BrbItem
    from app.models.purchaseBill import PurchaseBillMaster

    oi_ids = [i.order_item_id for i in gin.items if i.order_item_id and _d(i.issue_qty) > 0]
    if not oi_ids:
        return None, []
    oi_map = {o.id: o for o in OrderItem.query.filter(OrderItem.id.in_(oi_ids)).all()}

    received = dict(db.session.query(GrnItem.order_item_id, func.sum(GrnItem.current_received_qty))
                    .join(GrnMaster, GrnMaster.id == GrnItem.grn_id)
                    .filter(GrnItem.order_item_id.in_(oi_ids), GrnMaster.workflow_status == "Approved")
                    .group_by(GrnItem.order_item_id).all())
    billed = dict(db.session.query(GrnItem.order_item_id, func.sum(BrbItem.billing_qty))
                  .join(BrbItem, BrbItem.grn_item_id == GrnItem.id)
                  .join(BrbMaster, BrbMaster.id == BrbItem.brb_id)
                  .join(PurchaseBillMaster, PurchaseBillMaster.brr_id == BrbMaster.brr_id)
                  .filter(GrnItem.order_item_id.in_(oi_ids), BrbMaster.workflow_status == "Approved",
                          PurchaseBillMaster.workflow_status == "Approved",
                          ~PurchaseBillMaster.mode.ilike("%proforma%"))
                  .group_by(GrnItem.order_item_id).all())
    earlier = dict(db.session.query(GinItem.order_item_id, func.sum(GinItem.issue_qty))
                   .join(GinMaster, GinMaster.id == GinItem.gin_id)
                   .filter(GinItem.order_item_id.in_(oi_ids), GinMaster.id != gin.id,
                           GinMaster.issue_category == "Return_to_Vendor",
                           GinMaster.workflow_status == "Approved",
                           (GinMaster.gin_date < gin.gin_date)
                           | ((GinMaster.gin_date == gin.gin_date) & (GinMaster.id < gin.id)))
                   .group_by(GinItem.order_item_id).all())

    grnc_id, grnc_code = _cc(GRNC_CC_CODE)
    if grnc_id is None:
        return None, []
    cc_map = _build_item_cc_map({o.item_code for o in oi_map.values()},
                                {_asset_code_of(o) for o in oi_map.values()})
    lines, total = [], Decimal("0")
    left ={oid: max(_d(received.get(oid)) - _d(billed.get(oid)) - _d(earlier.get(oid)), Decimal("0"))
            for oid in oi_ids}
    for it in gin.items:
        oi = oi_map.get(it.order_item_id)
        if not oi:
            continue
        qty = min(_d(it.issue_qty), left.get(oi.id, Decimal("0")))
        if qty <= 0:
            continue
        left[oi.id] -= qty
        amt = (qty * _d(oi.rate)).quantize(Decimal("0.01"))
        if amt <= 0:
            continue
        asset_code = _asset_code_of(oi)
        cc_id, cc_code = _item_cc(oi.item_code, cc_map, asset_code=asset_code)
        lines.append(_line(cc_id, cc_code, "Cr", amt, gin.project_code,
                           f"Returned to vendor before billing: {oi.item_code or asset_code} qty={qty}", it.id))
        total += amt
    if total <= 0:
        return None, []
    lines.append(_line(grnc_id, grnc_code, "Dr", total, gin.project_code,
                       f"Unbilled receipt returned: GIN {gin.gin_no}"))
    return _header(gin.gin_date, gin.gin_no, gin.project_code), lines


def _gin_site_transfer_out(gin):
    """
    Site transfer, SENDING project (the GIN's project): the material's cost
    leaves this project —  Dr ITRC / Cr item cost CC  — at its issued stock
    value. The receiving GRN books the same value into its project.
    """
    from app.models.stockLedger import StockLedger
    itrc_id, itrc_code = _cc(ITRC_CC_CODE)
    if itrc_id is None:
        return None, []
    values = {sl.source_line_id: abs(_d(sl.amount)) for sl in StockLedger.query.filter_by(
        source_type="gin", source_id=gin.id, is_reversal=False).all()}
    oi_ids = [i.order_item_id for i in gin.items if i.order_item_id]
    oi_map = {o.id: o for o in OrderItem.query.filter(OrderItem.id.in_(oi_ids)).all()} if oi_ids else {}
    cc_map = _build_item_cc_map({o.item_code for o in oi_map.values()},
                                {_asset_code_of(o) for o in oi_map.values()})
    lines, total = [], Decimal("0")
    for it in gin.items:
        qty = _d(it.issue_qty)
        if qty <= 0:
            continue
        oi = oi_map.get(it.order_item_id)
        amt = values.get(it.id)
        if amt is None:      # no stock-out entry yet → order rate
            amt = (qty * _d(oi.rate if oi else it.rate)).quantize(Decimal("0.01"))
        amt = Decimal(amt).quantize(Decimal("0.01"))
        if amt <= 0:
            continue
        asset_code = _asset_code_of(oi)
        code = (oi.item_code if oi else None) or asset_code
        cc_id, cc_code = _item_cc(code, cc_map, asset_code=asset_code)
        lines.append(_line(cc_id, cc_code, "Cr", amt, gin.project_code,
                           f"Transferred out to another site: {code or ''} qty={qty}", it.id))
        total += amt
    if total <= 0:
        return None, []
    lines.append(_line(itrc_id, itrc_code, "Dr", total, gin.project_code,
                       f"Site transfer out (in transit): GIN {gin.gin_no}"))
    return _header(gin.gin_date, gin.gin_no, gin.project_code), lines


def _transfer_rates(oi_ids):
    """{order item: Σ issued value ÷ Σ issued qty} of the approved sending GINs."""
    from app.extensions import db
    from sqlalchemy import func
    from app.models.ginMaster import GinMaster, GinItem
    from app.models.stockLedger import StockLedger
    if not oi_ids:
        return {}
    rows = (db.session.query(GinItem.order_item_id, func.sum(GinItem.issue_qty),
                             func.sum(func.abs(StockLedger.amount)))
            .join(GinMaster, GinMaster.id == GinItem.gin_id)
            .outerjoin(StockLedger, (StockLedger.source_type == "gin")
                       & (StockLedger.source_id == GinMaster.id)
                       & (StockLedger.source_line_id == GinItem.id)
                       & (StockLedger.is_reversal.is_(False)))
            .filter(GinItem.order_item_id.in_(oi_ids),
                    GinMaster.issue_category.in_(list(GIN_STOCK_TRANSFER_CATEGORIES)),
                    GinMaster.workflow_status == "Approved")
            .group_by(GinItem.order_item_id).all())
    return {oid: _d(val) / _d(qty) for oid, qty, val in rows if _d(qty) > 0 and _d(val) > 0}


def _grn_site_transfer_in(grn):
    """
    Site transfer, RECEIVING project (the GRN's project): the material's cost
    arrives —  Dr item cost CC / Cr ITRC  — valued like the sending GIN
    (actual issued value per order item ÷ issued qty), else the order rate,
    so ITRC nets to zero once both sides are posted.
    """
    itrc_id, itrc_code = _cc(ITRC_CC_CODE)
    if itrc_id is None:
        return None, []
    oi_ids = [i.order_item_id for i in grn.items if i.order_item_id]
    oi_map = {o.id: o for o in OrderItem.query.filter(OrderItem.id.in_(oi_ids)).all()} if oi_ids else {}
    rates = _transfer_rates(oi_ids)
    cc_map = _build_item_cc_map({(i.item_code or (oi_map[i.order_item_id].item_code
                                  if i.order_item_id in oi_map else None)) for i in grn.items},
                                {_asset_code_of(i, oi_map.get(i.order_item_id)) for i in grn.items})
    lines, total = [], Decimal("0")
    for it in grn.items:
        qty = _d(it.current_received_qty)
        if qty <= 0:
            continue
        oi = oi_map.get(it.order_item_id)
        rate = rates.get(it.order_item_id) or (_d(oi.rate) if oi else Decimal("0"))
        amt = (qty * rate).quantize(Decimal("0.01"))
        if amt <= 0:
            continue
        asset_code = _asset_code_of(it, oi)
        code = it.item_code or (oi.item_code if oi else None) or asset_code
        cc_id, cc_code = _item_cc(code, cc_map, asset_code=asset_code)
        lines.append(_line(cc_id, cc_code, "Dr", amt, grn.project_code,
                           f"Received from another site: {code or ''} qty={qty}", it.id))
        total += amt
    if total <= 0:
        return None, []
    lines.append(_line(itrc_id, itrc_code, "Cr", total, grn.project_code,
                       f"Site transfer in: GRN {grn.grn_no}"))
    return _header(grn.grn_date, grn.grn_no, grn.project_code), lines


# ─────────────────────────────────────────────────────────────────
# Stock ledger entries (called from GRN/GIN approval hooks)
# ─────────────────────────────────────────────────────────────────

def post_grn_stock(grn_id, user_id=None):
    """
    Create stock-in entries for each GRN item — category-aware.

    Purchases_Order / With_Out_Purchases_Order / Loan_Return:
      +qty at PO rate (normal stock-in)
    Site_Transfer_Order:
      +qty at the value the sending project issued it at (same as the
      accounts, see _grn_site_transfer_in), else the order rate
    Customer_Supply_Order / Returnable_Inventory:
      +qty at ZERO rate — the customer's or a lender's material. No cost was
      booked for it, so a value here would show stock and profit we don't have.
    """
    from app.models.grnMaster import GrnMaster
    from .stock_ledger_service import post_stock_entry
    from .perpetual_inventory_config import normalise_category

    grn = GrnMaster.query.get(grn_id)
    if not grn:
        return []

    category = normalise_category(grn.received_category)
    not_our_cost = category in GRN_NOT_OUR_COST_CATEGORIES

    oi_ids = [item.order_item_id for item in grn.items if item.order_item_id]
    oi_map = {}
    if oi_ids:
        for oi in OrderItem.query.filter(OrderItem.id.in_(oi_ids)).all():
            oi_map[oi.id] = oi
    transfer_rates = _transfer_rates(oi_ids) if category in GRN_TRANSFER_CATEGORIES else {}

    from app.models.item import Item
    # every line's item master (stock is kept per item, not per PO line)
    all_codes = {item.item_code or (oi_map[item.order_item_id].item_code
                                    if item.order_item_id in oi_map else None)
                 for item in grn.items} - {None}
    item_by_code = {}
    if all_codes:
        for it in Item.query.filter(Item.item_code.in_(list(all_codes))).all():
            item_by_code[it.item_code] = it

    entries = []
    for item in grn.items:
        qty = _d(item.current_received_qty)
        if qty <= 0:
            continue

        rate = Decimal("0")
        item_code = item.item_code
        oi = oi_map.get(item.order_item_id)
        if oi:
            rate = _d(oi.rate)
            if not item_code:
                item_code = oi.item_code

        rate = transfer_rates.get(item.order_item_id) or rate
        if not_our_cost:
            rate = Decimal("0")

        master_item = (oi.item if oi is not None and getattr(oi, "item", None) is not None
                       else item_by_code.get(item_code))
        resolved_item_id = master_item.id if master_item else None
        if not resolved_item_id:
            continue

        entry = post_stock_entry(
            source_type="grn",
            source_id=grn.id,
            source_line_id=item.id,
            transaction_date=grn.grn_date,
            item_id=resolved_item_id,
            item_code=item_code,
            project_code=grn.project_code,
            location_id=item.store_location,
            quantity=qty,
            rate=rate,
            user_id=user_id,
            supplier_batch_no=item.supplier_batch_no,
            order_item_id=item.order_item_id,
        )
        if entry:
            entries.append(entry)

    return entries


def _free_order_items(oi_ids):
    """PO lines whose receipts entered stock at zero value (customer's or
    borrowed material): they also leave stock at zero, so sending them back
    never takes away the value of our own stock of the same item."""
    from app.extensions import db
    from sqlalchemy import func
    from app.models.grnMaster import GrnItem
    from app.models.stockLedger import StockLedger
    if not oi_ids:
        return set()
    rows = (db.session.query(GrnItem.order_item_id, func.sum(StockLedger.quantity), func.sum(StockLedger.amount))
            .join(StockLedger, (StockLedger.source_type == "grn") & (StockLedger.source_id == GrnItem.grn_id)
                  & (StockLedger.source_line_id == GrnItem.id))
            .filter(GrnItem.order_item_id.in_(list(oi_ids)))
            .group_by(GrnItem.order_item_id).all())
    return {oid for oid, qty, val in rows if _d(qty) > 0 and _d(val) == 0}


def _gin_stock_lines(gin):
    """[(GinItem, qty, stock item id, item code)] — the lines of a GIN that move
    the stock ledger. A line without an item master (an Asset Code line) is not
    in it: the GRN skipped it too, its quantity lives in the asset register."""
    from app.models.item import Item
    from .stock_ledger_service import stock_ledger_key, stock_ledger_item_code
    oi_ids = [i.order_item_id for i in gin.items if i.order_item_id]
    oi_map = {o.id: o for o in OrderItem.query.filter(OrderItem.id.in_(oi_ids)).all()} if oi_ids else {}
    direct = [i.item_id for i in gin.items if i.item_id and not i.order_item_id]
    item_map = {i.id: i for i in Item.query.filter(Item.id.in_(direct)).all()} if direct else {}
    out = []
    for line in gin.items:
        qty = _d(line.issue_qty)
        if qty <= 0 or not (line.order_item_id or line.item_id):
            continue
        if line.order_item_id:
            oi = oi_map.get(line.order_item_id)
            code = oi.item_code if oi else None
            key = (oi.item.id if oi is not None and getattr(oi, "item", None) is not None
                   else line.item_id or stock_ledger_key(line.order_item_id, None))
        else:
            key = line.item_id
            it = item_map.get(key)
            code = (it.item_code if it else None) or stock_ledger_item_code(key, gin.project_code)
        if key:
            out.append((line, qty, key, code))
    return out


def gin_stock_problem(gin):
    """
    Why the stores can't give what this GIN issues, or None.
    Checked per item and store location: material received at one location does
    not make another location's stock available (it would go below zero there).
    Lines already taken out of stock (an approved GIN) are not counted again.
    """
    from sqlalchemy import func
    from app.extensions import db
    from app.models.stockLedger import StockLedger
    done = {r[0] for r in db.session.query(StockLedger.source_line_id).filter_by(
        source_type="gin", source_id=gin.id, is_reversal=False)}
    need = {}
    for line, qty, key, code in _gin_stock_lines(gin):
        if line.id in done or getattr(line, "is_asset", False):
            continue
        n = need.setdefault((key, line.stock_location or None), [Decimal("0"), code])
        n[0] += qty
    if not need:
        return None
    have = {}
    for item_id, loc, qty in (db.session.query(StockLedger.item_id, StockLedger.location_id, func.sum(StockLedger.quantity))
                              .filter(StockLedger.project_code == gin.project_code,
                                      StockLedger.item_id.in_({k[0] for k in need}))
                              .group_by(StockLedger.item_id, StockLedger.location_id)):
        have[(item_id, loc or None)] = have.get((item_id, loc or None), Decimal("0")) + _d(qty)
    for (key, loc), (qty, code) in need.items():
        here = have.get((key, loc), Decimal("0"))
        if qty > here:
            others = [f"{o or 'no location'}: {q:f}" for (i, o), q in have.items() if i == key and o != loc and q > 0]
            return (f"Only {max(here, Decimal('0')):f} qty of item {code} in stock at {loc or 'no location'}, "
                    f"{qty:f} needed" + (f". In stock at {', '.join(others)}" if others else ""))
    return None


def post_gin_stock(gin_id, user_id=None):
    """
    Create stock-out entries for each GIN item — category-aware.
    Rate = that of the batches taken (chosen batch, else oldest first); stock
    received before batches began is issued at its weighted average (WAC).
    Quantity is stored as NEGATIVE (stock-out).

    All categories reduce stock. The category is recorded in the stock ledger
    for reporting, but the stock movement itself is the same.
    """
    from app.models.ginMaster import GinMaster
    from .stock_ledger_service import post_stock_entry, get_gin_item_rate

    gin = GinMaster.query.get(gin_id)
    if not gin:
        return []

    lines = _gin_stock_lines(gin)
    free = _free_order_items({l.order_item_id for l, *_ in lines if l.order_item_id})
    entries = []
    for line, qty, key, item_code in lines:
        rate = Decimal("0")
        if line.order_item_id not in free:
            # for stock without batches: the average on the issue date; an issue
            # dated before the receipt has none yet, so today's instead of zero
            at = dict(item_id=key, project_code=gin.project_code, location_id=line.stock_location)
            rate = get_gin_item_rate(**at, as_of=gin.gin_date) or get_gin_item_rate(**at)

        entry = post_stock_entry(
            source_type="gin",
            source_id=gin.id,
            source_line_id=line.id,
            transaction_date=gin.gin_date,
            item_id=key,
            item_code=item_code,
            project_code=gin.project_code,
            location_id=line.stock_location,
            quantity=-qty,
            rate=rate,
            user_id=user_id,
            batch_id=line.stock_batch_id,
            order_item_id=line.order_item_id if gin.issue_category in GIN_VENDOR_RETURN_CATEGORIES else None,
            at_batch_rate=True,
        )
        if entry:
            # the line shows what its batches really cost
            line.rate, line.amount = entry.rate, -_d(entry.amount)
            entries.append(entry)

    return entries

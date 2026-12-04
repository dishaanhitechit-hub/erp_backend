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
  - Customer_Supply_Order GRNs enter stock at zero cost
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


def _item_cc(item_code_str, cc_map=None):
    """Resolve CC from Item master's cc_code_id. Returns (cc_id, cc_code_str).
    When cc_map is provided (from _build_item_cc_map), uses it for O(1) lookup."""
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


def _build_item_cc_map(item_codes):
    """Batch-load Item → CCCode mapping. Returns {item_code: (cc_id, cc_code)}."""
    if not item_codes:
        return {}
    from app.models.item import Item
    from app.models.cc_code import CCCode
    items = Item.query.filter(Item.item_code.in_(list(item_codes))).all()
    cc_ids = {i.cc_code_id for i in items if i.cc_code_id}
    cc_objs = {cc.id: cc for cc in CCCode.query.filter(CCCode.id.in_(list(cc_ids))).all()} if cc_ids else {}
    result = {}
    for i in items:
        cc = cc_objs.get(i.cc_code_id)
        if cc:
            result[i.item_code] = (cc.id, cc.cc_code)
    return result


# ─────────────────────────────────────────────────────────────────
# GRN posting rule (accounting entries)
# ─────────────────────────────────────────────────────────────────

def post_grn_accounting(source_id):
    """
    GRN accounting entries — category-aware with perpetual inventory support.

    Legacy mode (perpetual OFF or before cutoff):
      Returns no-op. Accounting is deferred to PB.

    Perpetual mode (perpetual ON and on/after cutoff):
      Purchases_Order / With_Out_Purchases_Order / Returnable / Loan_Return:
        Dr SIH (Stock-in-Hand asset) / Cr GRNC (GRN Clearing)
      Site_Transfer_Order:
        No GL posting (internal stock movement, no external value entry)
      Customer_Supply_Order:
        No GL posting (zero-cost stock, no value to record)
    """
    from app.models.grnMaster import GrnMaster

    grn = GrnMaster.query.get(source_id)
    if not grn:
        from .posting_engine import PostingError
        raise PostingError(f"GRN {source_id} not found")

    category = (grn.received_category or "").strip()

    if not is_perpetual_active(grn.grn_date):
        return None, []

    # Site transfers and customer supply have no monetary GL impact
    if category in GRN_TRANSFER_CATEGORIES or category in GRN_CUSTOMER_SUPPLY_CATEGORIES:
        return None, []

    # Resolve system CCs
    sih_cc_id, sih_cc_code = _resolve_cc_id(SIH_CC_CODE)
    if sih_cc_id is None:
        from .posting_engine import PostingError
        raise PostingError(
            f"Stock-in-Hand CC '{SIH_CC_CODE}' not found in cc_codes master. "
            "Create it before enabling perpetual inventory."
        )

    grnc_cc_id, grnc_cc_code = _resolve_cc_id(GRNC_CC_CODE)
    if grnc_cc_id is None:
        from .posting_engine import PostingError
        raise PostingError(
            f"GRN Clearing CC '{GRNC_CC_CODE}' not found in cc_codes master. "
            "Create it before enabling perpetual inventory."
        )

    # Perpetual mode: Dr SIH (stock asset) / Cr GRNC (clearing)
    oi_ids = [item.order_item_id for item in grn.items if item.order_item_id]
    oi_map = {}
    if oi_ids:
        for oi in OrderItem.query.filter(OrderItem.id.in_(oi_ids)).all():
            oi_map[oi.id] = oi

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

        amt = (qty * rate).quantize(Decimal("0.01"))
        if amt <= 0:
            continue

        item_label = f"{item_code} {item_name}" if item_name else (item_code or "")
        lines.append({
            "account_type": "CC",
            "cc_id": sih_cc_id,
            "dr_cr": "Dr",
            "amount": amt,
            "project_code": grn.project_code,
            "cost_centre_code": sih_cc_code,
            "source_line_id": item.id,
            "narration": f"GRN stock-in: {item_label} qty={qty}",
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
            "narration": f"GRN Clearing: GRN {grn.grn_no}",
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
    from .stock_ledger_service import get_gin_item_rate

    gin = GinMaster.query.get(source_id)
    if not gin:
        from .posting_engine import PostingError
        raise PostingError(f"GIN {source_id} not found")

    category = (gin.issue_category or "").strip()
    perpetual = is_perpetual_active(gin.gin_date)

    # Site transfers and customer returns have no GL impact in either mode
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

    all_item_codes = set()
    for oi in oi_map.values():
        if oi.item_code:
            all_item_codes.add(oi.item_code)
    for it in item_map.values():
        if it.item_code:
            all_item_codes.add(it.item_code)
    cc_map = _build_item_cc_map(all_item_codes)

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

        if item.item_id:
            resolved_item_id = item.item_id
            it_obj = item_map.get(item.item_id)
            item_code = it_obj.item_code if it_obj else None
            item_name = it_obj.item_name if it_obj else None
        elif item.order_item_id:
            resolved_item_id = item.order_item_id
            oi = oi_map.get(item.order_item_id)
            item_code = oi.item_code if oi else None
            item_name = None
        else:
            continue
        item_label = f"{item_code} {item_name}" if item_name else (item_code or "")

        rate = get_gin_item_rate(
            item_id=resolved_item_id,
            project_code=gin.project_code,
            location_id=item.stock_location,
        )
        amt = (qty * rate).quantize(Decimal("0.01"))
        if amt <= 0:
            continue

        cc_id, cc_code = _item_cc(item_code, cc_map)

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
# Stock ledger entries (called from GRN/GIN approval hooks)
# ─────────────────────────────────────────────────────────────────

def post_grn_stock(grn_id, user_id=None):
    """
    Create stock-in entries for each GRN item — category-aware.

    Purchases_Order / With_Out_Purchases_Order / Returnable / Loan_Return:
      +qty at PO rate (normal stock-in)
    Site_Transfer_Order:
      +qty at PO rate, tagged as transfer
    Customer_Supply_Order:
      +qty at ZERO rate (customer-provided material, no cost)
    """
    from app.models.grnMaster import GrnMaster
    from .stock_ledger_service import post_stock_entry

    grn = GrnMaster.query.get(grn_id)
    if not grn:
        return []

    category = (grn.received_category or "").strip()
    is_customer_supply = category in GRN_CUSTOMER_SUPPLY_CATEGORIES

    oi_ids = [item.order_item_id for item in grn.items if item.order_item_id]
    oi_map = {}
    if oi_ids:
        for oi in OrderItem.query.filter(OrderItem.id.in_(oi_ids)).all():
            oi_map[oi.id] = oi

    from app.models.item import Item
    non_po_codes = [item.item_code for item in grn.items
                    if not item.order_item_id and item.item_code]
    item_by_code = {}
    if non_po_codes:
        for it in Item.query.filter(Item.item_code.in_(non_po_codes)).all():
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

        if is_customer_supply:
            rate = Decimal("0")

        if item.order_item_id:
            resolved_item_id = item.order_item_id
        else:
            master_item = item_by_code.get(item.item_code)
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
        )
        if entry:
            entries.append(entry)

    return entries


def post_gin_stock(gin_id, user_id=None):
    """
    Create stock-out entries for each GIN item — category-aware.
    Rate = WAC from stock_ledger_service.get_gin_item_rate().
    Quantity is stored as NEGATIVE (stock-out).

    All categories reduce stock. The category is recorded in the stock ledger
    for reporting, but the stock movement itself is the same.
    """
    from app.models.ginMaster import GinMaster
    from .stock_ledger_service import post_stock_entry, get_gin_item_rate

    gin = GinMaster.query.get(gin_id)
    if not gin:
        return []

    oi_ids = [item.order_item_id for item in gin.items if item.order_item_id]
    oi_map = {}
    if oi_ids:
        for oi in OrderItem.query.filter(OrderItem.id.in_(oi_ids)).all():
            oi_map[oi.id] = oi

    from app.models.item import Item
    direct_item_ids = [item.item_id for item in gin.items if item.item_id and not item.order_item_id]
    item_map = {}
    if direct_item_ids:
        for it in Item.query.filter(Item.id.in_(direct_item_ids)).all():
            item_map[it.id] = it

    entries = []
    for item in gin.items:
        qty = _d(item.issue_qty)
        if qty <= 0:
            continue

        if item.item_id:
            resolved_item_id = item.item_id
            it_obj = item_map.get(item.item_id)
            item_code = it_obj.item_code if it_obj else None
        elif item.order_item_id:
            resolved_item_id = item.order_item_id
            oi = oi_map.get(item.order_item_id)
            item_code = oi.item_code if oi else None
        else:
            continue

        rate = get_gin_item_rate(
            item_id=resolved_item_id,
            project_code=gin.project_code,
            location_id=item.stock_location,
        )

        entry = post_stock_entry(
            source_type="gin",
            source_id=gin.id,
            source_line_id=item.id,
            transaction_date=gin.gin_date,
            item_id=resolved_item_id,
            item_code=item_code,
            project_code=gin.project_code,
            location_id=item.stock_location,
            quantity=-qty,
            rate=rate,
            user_id=user_id,
        )
        if entry:
            entries.append(entry)

    return entries

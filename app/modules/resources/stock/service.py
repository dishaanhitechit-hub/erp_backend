from app.utils.pagination import set_pagination
from decimal import Decimal
from collections import defaultdict
from sqlalchemy import func
from sqlalchemy.orm import joinedload
from app.extensions import db

from app.models.grnMaster import GrnMaster, GrnItem
from app.models.ginMaster import GinMaster, GinItem
from app.models.orderMaster import OrderItem
from app.models.item import Item
from app.models.asset import Asset
from app.models.cc_code import CCCode
from app.response import res


def _fmt_date(d):
    if d is None:
        return None
    return d.strftime("%Y-%m-%d")


# ══════════════════════════════════════════════════════════════════
# STOCK LIST  —  grouped by CC Code
# ══════════════════════════════════════════════════════════════════

def get_stock_list(project_code, item_category=None, page=1, limit=10, cc_codes=None):

    # ── received from GRN ────────────────────────────────────────
    grn_q = (
        db.session.query(
            OrderItem.item_code.label("item_code"),
            OrderItem.asset_code.label("asset_code"),
            OrderItem.is_asset.label("is_asset"),
            func.coalesce(func.sum(GrnItem.current_received_qty), 0).label("total_received_qty"),
            func.coalesce(
                func.sum(GrnItem.current_received_qty * OrderItem.rate), 0
            ).label("total_received_amount"),
        )
        .join(GrnMaster, GrnMaster.id == GrnItem.grn_id)
        .join(OrderItem, OrderItem.id == GrnItem.order_item_id)
        .filter(
            GrnMaster.project_code == project_code,
            GrnMaster.workflow_status == "Approved",
        )
    )
    if item_category:
        grn_q = grn_q.filter(GrnMaster.item_category == item_category)

    grn_rows = grn_q.group_by(
        OrderItem.item_code, OrderItem.asset_code, OrderItem.is_asset
    ).all()

    if not grn_rows:
        return res("Stock list fetched", [], 200)

    normal_codes = [r.item_code  for r in grn_rows if not r.is_asset and r.item_code]
    asset_codes  = [r.asset_code for r in grn_rows if r.is_asset and r.asset_code]

    # ── issued from GIN (PO-based: via OrderItem) ─────────────────
    gin_filter = []
    if normal_codes:
        gin_filter.append(OrderItem.item_code.in_(normal_codes))
    if asset_codes:
        gin_filter.append(OrderItem.asset_code.in_(asset_codes))

    gin_q = (
        db.session.query(
            OrderItem.item_code.label("item_code"),
            OrderItem.asset_code.label("asset_code"),
            func.coalesce(func.sum(GinItem.issue_qty), 0).label("total_issued_qty"),
            func.coalesce(
                func.sum(GinItem.issue_qty * OrderItem.rate), 0
            ).label("total_issued_amount"),
        )
        .join(GinMaster, GinMaster.id == GinItem.gin_id)
        .join(OrderItem, OrderItem.id == GinItem.order_item_id)
        .filter(
            GinMaster.project_code == project_code,
            GinMaster.workflow_status == "Approved",
            db.or_(*gin_filter) if gin_filter else db.false(),
        )
    )
    if item_category:
        gin_q = gin_q.filter(GinMaster.item_category == item_category)

    gin_map = {}
    for r in gin_q.group_by(OrderItem.item_code, OrderItem.asset_code).all():
        gin_map[(r.item_code, r.asset_code)] = {
            "total_issued_qty": Decimal(str(r.total_issued_qty or 0)),
            "total_issued_amount": Decimal(str(r.total_issued_amount or 0)),
        }

    # ── issued from GIN (stock-based: via Item, no PO) ───────────
    # Project_Consumption and similar categories issue from stock
    # using item_id (Item.id) instead of order_item_id.
    if normal_codes:
        gin_stock_q = (
            db.session.query(
                Item.item_code.label("item_code"),
                func.coalesce(func.sum(GinItem.issue_qty), 0).label("total_issued_qty"),
                func.coalesce(
                    func.sum(GinItem.issue_qty * GinItem.rate), 0
                ).label("total_issued_amount"),
            )
            .join(GinMaster, GinMaster.id == GinItem.gin_id)
            .join(Item, Item.id == GinItem.item_id)
            .filter(
                GinMaster.project_code == project_code,
                GinMaster.workflow_status == "Approved",
                GinItem.order_item_id.is_(None),
                GinItem.item_id.isnot(None),
                Item.item_code.in_(normal_codes),
            )
        )
        if item_category:
            gin_stock_q = gin_stock_q.filter(GinMaster.item_category == item_category)

        for r in gin_stock_q.group_by(Item.item_code).all():
            key = (r.item_code, None)
            if key in gin_map:
                gin_map[key]["total_issued_qty"] += Decimal(str(r.total_issued_qty or 0))
                gin_map[key]["total_issued_amount"] += Decimal(str(r.total_issued_amount or 0))
            else:
                gin_map[key] = {
                    "total_issued_qty": Decimal(str(r.total_issued_qty or 0)),
                    "total_issued_amount": Decimal(str(r.total_issued_amount or 0)),
                }

    # ── item master (normal + asset) ─────────────────────────────
    item_map = (
        {i.item_code: i for i in db.session.query(Item).filter(Item.item_code.in_(normal_codes)).all()}
        if normal_codes else {}
    )
    asset_map = (
        {a.asset_code: a for a in db.session.query(Asset).filter(Asset.asset_code.in_(asset_codes)).all()}
        if asset_codes else {}
    )

    # ── CC code map ──────────────────────────────────────────────
    cc_ids = (
        [item_map[c].cc_code_id  for c in normal_codes if c in item_map and item_map[c].cc_code_id] +
        [asset_map[c].cc_code_id for c in asset_codes  if c in asset_map and asset_map[c].cc_code_id]
    )
    cc_map = (
        {cc.id: cc for cc in db.session.query(CCCode).filter(CCCode.id.in_(cc_ids)).all()}
        if cc_ids else {}
    )

    # ── group by CC code ─────────────────────────────────────────
    groups = defaultdict(lambda: {"items": [], "totalStockAmount": Decimal('0')})

    for row in grn_rows:
        if row.is_asset:
            code      = row.asset_code
            master    = asset_map.get(code)
            item_name = master.asset_name if master else None
        else:
            code      = row.item_code
            master    = item_map.get(code)
            item_name = master.item_name if master else None

        gin = gin_map.get((row.item_code, row.asset_code))

        receivedQty = Decimal(str(row.total_received_qty or 0))
        receivedAmt = Decimal(str(row.total_received_amount or 0))
        issuedQty   = gin["total_issued_qty"] if gin else Decimal('0')
        issuedAmt   = gin["total_issued_amount"] if gin else Decimal('0')

        stockQty    = receivedQty - issuedQty
        stockAmount = receivedAmt - issuedAmt

        rate = (receivedAmt / receivedQty) if receivedQty else Decimal('0')

        cc_id     = master.cc_code_id if master else None
        cc        = cc_map.get(cc_id) if cc_id else None
        group_key = cc_id or "__none__"

        groups[group_key]["ccCode"] = cc.cc_code if cc else None
        groups[group_key]["ccName"] = cc.cc_name if cc else None
        groups[group_key]["totalStockAmount"] = groups[group_key]["totalStockAmount"] + stockAmount
        groups[group_key]["items"].append({
            "itemCode":       code,
            "itemName":       item_name,
            "unit":           master.unit.unit_name if master and master.unit else None,
            "isAsset":        bool(row.is_asset),
            "rate":           float(rate),
            "receivedQty":    float(receivedQty),
            "receivedAmount": float(receivedAmt),
            "issuedQty":      float(issuedQty),
            "issuedAmount":   float(issuedAmt),
            "stockQty":       float(stockQty),
            "stockAmount":    float(stockAmount),
        })

    # ── filter by cc_codes (case-insensitive, multi-value) ───────
    if cc_codes:
        allowed = {c.lower() for c in cc_codes}
        groups = {
            k: v for k, v in groups.items()
            if v.get("ccCode") and v["ccCode"].lower() in allowed
        }

    # ── build full list with slNo ────────────────────────────────
    all_groups = []
    for group_sl, group_data in enumerate(groups.values(), start=1):
        all_groups.append({
            "slNo":             group_sl,
            "ccCode":           group_data["ccCode"],
            "ccName":           group_data["ccName"],
            "totalStockAmount": float(group_data["totalStockAmount"]),
            "items": [
                {"slNo": f"{group_sl}.{i}", **item_row}
                for i, item_row in enumerate(group_data["items"], start=1)
            ],
        })

    # ── paginate on CC code groups ───────────────────────────────
    total_groups = len(all_groups)
    total_pages  = max(1, -(-total_groups // limit))   # ceiling division
    page         = max(1, min(page, total_pages))
    start        = (page - 1) * limit
    paged        = all_groups[start: start + limit]
    set_pagination(total_groups, page, limit)  # standard top-level "pagination"

    return res("Stock list fetched", {
        "pagination": {
            "currentPage": page,
            "totalPages":  total_pages,
            "totalGroups": total_groups,
            "limit":       limit,
        },
        "data": paged,
    }, 200)


# ══════════════════════════════════════════════════════════════════
# STOCK ITEM DETAIL  —  GRN & GIN breakdown, with search + date range
# ══════════════════════════════════════════════════════════════════

def _paginate(entries, page, limit):
    total      = len(entries)
    total_pages = max(1, -(-total // limit))
    page       = max(1, min(page, total_pages))
    start      = (page - 1) * limit
    return {
        "currentPage": page,
        "totalPages":  total_pages,
        "total":       total,
        "limit":       limit,
        "entries":     entries[start: start + limit],
    }


def _build_item_detail(project_code, item_code, is_asset=False, from_date=None, to_date=None,
                       grn_page=1, gin_page=1, entries_limit=10):

    item_filter = (
        (OrderItem.asset_code == item_code) if is_asset
        else (OrderItem.item_code == item_code)
    )

    # ── GRN entries ──────────────────────────────────────────────
    grn_q = (
        db.session.query(
            GrnMaster.id.label("grn_id"),
            GrnMaster.grn_no,
            GrnMaster.grn_date,
            GrnItem.current_received_qty,
            GrnItem.store_location,
            OrderItem.rate,
        )
        .join(GrnItem, GrnItem.grn_id == GrnMaster.id)
        .join(OrderItem, OrderItem.id == GrnItem.order_item_id)
        .filter(
            GrnMaster.project_code == project_code,
            GrnMaster.workflow_status == "Approved",
            item_filter,
        )
    )
    if from_date:
        grn_q = grn_q.filter(GrnMaster.grn_date >= from_date)
    if to_date:
        grn_q = grn_q.filter(GrnMaster.grn_date <= to_date)

    grn_entries         = []
    total_received_qty  = Decimal('0')
    total_received_amt  = Decimal('0')
    for r in grn_q.order_by(GrnMaster.grn_date).all():
        qty    = Decimal(str(r.current_received_qty or 0))
        rate   = Decimal(str(r.rate or 0))
        amount = qty * rate
        total_received_qty += qty
        total_received_amt += amount
        grn_entries.append({
            "grnId":         r.grn_id,
            "grnNo":         r.grn_no,
            "grnDate":       _fmt_date(r.grn_date),
            "receivedQty":   float(qty),
            "rate":          float(rate),
            "amount":        float(amount),
            "storeLocation": r.store_location,
        })

    # ── GIN entries ──────────────────────────────────────────────
    gin_q = (
        db.session.query(
            GinMaster.id.label("gin_id"),
            GinMaster.gin_no,
            GinMaster.gin_date,
            GinItem.issue_qty,
            GinItem.item_used_location,
            OrderItem.rate,
        )
        .join(GinItem, GinItem.gin_id == GinMaster.id)
        .join(OrderItem, OrderItem.id == GinItem.order_item_id)
        .filter(
            GinMaster.project_code == project_code,
            GinMaster.workflow_status == "Approved",
            item_filter,
            GinItem.order_item_id.isnot(None),
        )
    )
    if from_date:
        gin_q = gin_q.filter(GinMaster.gin_date >= from_date)
    if to_date:
        gin_q = gin_q.filter(GinMaster.gin_date <= to_date)

    gin_entries        = []
    total_issued_qty   = Decimal('0')
    total_issued_amt   = Decimal('0')
    for r in gin_q.order_by(GinMaster.gin_date).all():
        qty    = Decimal(str(r.issue_qty or 0))
        rate   = Decimal(str(r.rate or 0))
        amount = qty * rate
        total_issued_qty += qty
        total_issued_amt += amount
        gin_entries.append({
            "ginId":       r.gin_id,
            "ginNo":       r.gin_no,
            "ginDate":     _fmt_date(r.gin_date),
            "issuedQty":   float(qty),
            "rate":        float(rate),
            "amount":      float(amount),
            "useLocation": r.item_used_location,
        })

    # ── item master ──────────────────────────────────────────────
    if is_asset:
        master     = db.session.query(Asset).filter(Asset.asset_code == item_code).first()
        item_name  = master.asset_name if master else None
        item_unit  = master.unit.unit_name if master and master.unit else None
    else:
        master     = db.session.query(Item).filter(Item.item_code == item_code).first()
        item_name  = master.item_name if master else None
        item_unit  = master.unit.unit_name if master and master.unit else None

    return {
        "summary": {
            "itemCode":            item_code,
            "itemName":            item_name,
            "unit":                item_unit,
            "isAsset":             is_asset,
            "totalReceivedQty":    float(total_received_qty),
            "totalReceivedAmount": float(total_received_amt),
            "totalIssuedQty":      float(total_issued_qty),
            "totalIssuedAmount":   float(total_issued_amt),
            "stockQty":            float(total_received_qty - total_issued_qty),
            "stockAmount":         float(total_received_amt - total_issued_amt),
        },
        "grnEntries": _paginate(grn_entries, grn_page, entries_limit),
        "ginEntries": _paginate(gin_entries, gin_page, entries_limit),
    }


def get_stock_item_detail(project_code, item_code=None, is_asset=False, search=None,
                          from_date=None, to_date=None,
                          grn_page=1, gin_page=1, entries_limit=10):

    if search:
        keyword = f"%{search}%"
        normal_items = (
            db.session.query(Item)
            .filter(db.or_(Item.item_code.ilike(keyword), Item.item_name.ilike(keyword)))
            .all()
        )
        asset_items = (
            db.session.query(Asset)
            .filter(db.or_(Asset.asset_code.ilike(keyword), Asset.asset_name.ilike(keyword)))
            .all()
        )
        if not normal_items and not asset_items:
            return res("No items found matching search", [], 200)

        result = (
            [_build_item_detail(project_code, i.item_code, False, from_date, to_date,
                                grn_page, gin_page, entries_limit) for i in normal_items] +
            [_build_item_detail(project_code, a.asset_code, True, from_date, to_date,
                                grn_page, gin_page, entries_limit) for a in asset_items]
        )
        return res("Stock item detail fetched", result, 200)

    if item_code:
        detail = _build_item_detail(project_code, item_code, is_asset, from_date, to_date,
                                    grn_page, gin_page, entries_limit)
        return res("Stock item detail fetched", detail, 200)

    return res("itemCode or search is required", [], 400)


# ══════════════════════════════════════════════════════════════════
# STOCK LEDGER SUMMARY  —  from stock_ledger table (WAC-based)
# Groups by CC code, shows each item's running qty/value/WAC
# ══════════════════════════════════════════════════════════════════

def get_stock_ledger_summary(project_code, as_of_date=None):
    from app.models.stockLedger import StockLedger
    from sqlalchemy import func as sqlfunc

    # Subquery: latest stock_ledger entry per (item, project, location)
    # Include reversal entries — their running_qty/running_value reflect the
    # actual post-cancellation balance after recalculate_running_balances().
    filters = [
        StockLedger.project_code == project_code,
    ]
    if as_of_date:
        filters.append(StockLedger.transaction_date <= as_of_date)

    sub = (
        db.session.query(
            StockLedger.item_id,
            StockLedger.item_code,
            StockLedger.location_id,
            sqlfunc.max(StockLedger.id).label("max_id"),
        )
        .filter(*filters)
        .group_by(StockLedger.item_id, StockLedger.item_code, StockLedger.location_id)
        .subquery()
    )

    rows = (
        db.session.query(
            StockLedger.item_id,
            StockLedger.item_code,
            StockLedger.location_id,
            StockLedger.running_qty,
            StockLedger.running_value,
        )
        .join(sub, StockLedger.id == sub.c.max_id)
        .filter(StockLedger.running_qty > 0)
        .all()
    )

    if not rows:
        return res("Stock ledger summary fetched", [], 200)

    # Enrich with item master + CC code info
    item_codes = list({r.item_code for r in rows if r.item_code})
    item_map = {}
    if item_codes:
        for i in db.session.query(Item).options(joinedload(Item.unit)).filter(Item.item_code.in_(item_codes)).all():
            item_map[i.item_code] = i

    cc_ids = list({item_map[c].cc_code_id for c in item_codes if c in item_map and item_map[c].cc_code_id})
    cc_map = {}
    if cc_ids:
        for cc in db.session.query(CCCode).filter(CCCode.id.in_(cc_ids)).all():
            cc_map[cc.id] = cc

    groups = defaultdict(lambda: {"items": [], "totalValue": Decimal("0")})

    for r in rows:
        rq = Decimal(str(r.running_qty or 0))
        rv = Decimal(str(r.running_value or 0))
        wac = (rv / rq).quantize(Decimal("0.01")) if rq > 0 else Decimal("0")

        master = item_map.get(r.item_code)
        cc_id = master.cc_code_id if master else None
        cc = cc_map.get(cc_id) if cc_id else None
        group_key = cc_id or "__none__"

        groups[group_key]["ccCode"] = cc.cc_code if cc else None
        groups[group_key]["ccName"] = cc.cc_name if cc else None
        groups[group_key]["totalValue"] += rv
        groups[group_key]["items"].append({
            "itemId": r.item_id,
            "itemCode": r.item_code,
            "itemName": master.item_name if master else None,
            "unit": master.unit.unit_name if master and master.unit else None,
            "locationId": r.location_id,
            "closingQty": float(rq),
            "wacRate": float(wac),
            "closingValue": float(rv),
        })

    result = []
    for sl, gdata in enumerate(groups.values(), start=1):
        result.append({
            "slNo": sl,
            "ccCode": gdata["ccCode"],
            "ccName": gdata["ccName"],
            "totalValue": float(gdata["totalValue"]),
            "items": [
                {"slNo": f"{sl}.{i}", **item}
                for i, item in enumerate(gdata["items"], start=1)
            ],
        })

    return res("Stock ledger summary fetched", result, 200)


# ══════════════════════════════════════════════════════════════════
# STOCK LEDGER MOVEMENTS  —  chronological entries for one item
# ══════════════════════════════════════════════════════════════════

def get_stock_ledger_movements(project_code, item_code, location_id=None,
                                from_date=None, to_date=None, page=1, limit=50):
    from app.models.stockLedger import StockLedger

    q = (
        StockLedger.query
        .filter(
            StockLedger.project_code == project_code,
            StockLedger.item_code == item_code,
        )
        .order_by(StockLedger.transaction_date.asc(), StockLedger.id.asc())
    )
    if location_id:
        q = q.filter(StockLedger.location_id == location_id)
    if from_date:
        q = q.filter(StockLedger.transaction_date >= from_date)
    if to_date:
        q = q.filter(StockLedger.transaction_date <= to_date)

    total = q.count()
    total_pages = max(1, -(-total // limit))
    page = max(1, min(page, total_pages))
    entries = q.offset((page - 1) * limit).limit(limit).all()

    # Get item master for name/unit
    master = db.session.query(Item).filter(Item.item_code == item_code).first()

    movements = []
    for e in entries:
        qty = float(e.quantity or 0)
        movements.append({
            "id": e.id,
            "date": _fmt_date(e.transaction_date),
            "sourceType": e.source_type,
            "sourceId": e.source_id,
            "type": "GRN" if qty > 0 else "GIN",
            "qty": abs(qty),
            "rate": float(e.rate or 0),
            "amount": float(e.amount or 0),
            "runningQty": float(e.running_qty or 0),
            "runningValue": float(e.running_value or 0),
            "wacRate": round(float(e.running_value or 0) / float(e.running_qty), 2)
                       if e.running_qty and float(e.running_qty) > 0 else 0,
            "locationId": e.location_id,
            "isReversal": e.is_reversal,
        })

    return res("Stock ledger movements fetched", {
        "item": {
            "itemCode": item_code,
            "itemName": master.item_name if master else None,
            "unit": master.unit.unit_name if master and master.unit else None,
        },
        "pagination": {
            "currentPage": page,
            "totalPages": total_pages,
            "total": total,
            "limit": limit,
        },
        "movements": movements,
    }, 200)


# ══════════════════════════════════════════════════════════════════
# CLOSING STOCK  —  CRUD
# ══════════════════════════════════════════════════════════════════

def get_closing_stock_list(project_code):
    from app.models.closingStock import ClosingStockMaster
    from app.models.accounting import FinancialYear

    records = (
        ClosingStockMaster.query
        .filter(ClosingStockMaster.project_code == project_code)
        .order_by(ClosingStockMaster.closing_date.desc())
        .all()
    )

    if not records:
        return res("Closing stock list fetched", [], 200)

    # Batch-load all referenced FY records in one query (avoid N+1)
    fy_ids = list({r.financial_year_id for r in records if r.financial_year_id})
    fy_map = {}
    if fy_ids:
        for fy in db.session.query(FinancialYear).filter(FinancialYear.id.in_(fy_ids)).all():
            fy_map[fy.id] = fy

    result = []
    for r in records:
        fy = fy_map.get(r.financial_year_id)
        result.append({
            "id": r.id,
            "closingDate": _fmt_date(r.closing_date),
            "fyCode": fy.fy_code if fy else None,
            "fyStartDate": _fmt_date(fy.start_date) if fy else None,
            "fyEndDate": _fmt_date(fy.end_date) if fy else None,
            "description": r.description,
            "totalItems": r.total_items,
            "totalValue": float(r.total_value or 0),
            "status": r.status,
            "createdAt": r.created_at.strftime("%Y-%m-%d %H:%M") if r.created_at else None,
        })

    return res("Closing stock list fetched", result, 200)


def get_closing_stock_detail(closing_stock_id):
    from app.models.closingStock import ClosingStockMaster, ClosingStockItem
    from app.models.accounting import FinancialYear

    master = ClosingStockMaster.query.get(closing_stock_id)
    if not master:
        return res("Closing stock not found", None, 404)

    fy = db.session.query(FinancialYear).get(master.financial_year_id)
    items = ClosingStockItem.query.filter_by(closing_stock_id=master.id).all()

    # Group items by CC code
    groups = defaultdict(lambda: {"items": [], "totalValue": Decimal("0")})
    for item in items:
        gk = item.cc_code or "__none__"
        groups[gk]["ccCode"] = item.cc_code
        groups[gk]["ccName"] = item.cc_name
        groups[gk]["totalValue"] += Decimal(str(item.closing_value or 0))
        groups[gk]["items"].append({
            "id": item.id,
            "itemCode": item.item_code,
            "itemName": item.item_name,
            "unit": item.unit,
            "locationId": item.location_id,
            "closingQty": float(item.closing_qty or 0),
            "wacRate": float(item.wac_rate or 0),
            "closingValue": float(item.closing_value or 0),
        })

    grouped = []
    for sl, gdata in enumerate(groups.values(), start=1):
        grouped.append({
            "slNo": sl,
            "ccCode": gdata["ccCode"],
            "ccName": gdata["ccName"],
            "totalValue": float(gdata["totalValue"]),
            "items": [
                {"slNo": f"{sl}.{i}", **it}
                for i, it in enumerate(gdata["items"], start=1)
            ],
        })

    return res("Closing stock detail fetched", {
        "id": master.id,
        "closingDate": _fmt_date(master.closing_date),
        "fyCode": fy.fy_code if fy else None,
        "description": master.description,
        "totalItems": master.total_items,
        "totalValue": float(master.total_value or 0),
        "status": master.status,
        "groups": grouped,
    }, 200)


def create_closing_stock(project_code, financial_year_id, closing_date, description, user_id):
    """
    Snapshot the stock_ledger running balances as of closing_date
    and store them as a ClosingStock record.
    """
    from app.models.closingStock import ClosingStockMaster, ClosingStockItem
    from app.models.stockLedger import StockLedger
    from app.models.accounting import FinancialYear
    from sqlalchemy import func as sqlfunc

    fy = FinancialYear.query.get(financial_year_id)
    if not fy:
        return res("Financial year not found", None, 404)

    # Check duplicate
    existing = ClosingStockMaster.query.filter_by(
        financial_year_id=financial_year_id,
        project_code=project_code,
    ).first()
    if existing:
        return res(
            f"Closing stock already exists for FY {fy.fy_code} (ID: {existing.id}). "
            "Delete the existing one first to recreate.",
            None, 409
        )

    # Get latest stock position per (item, location) as of closing_date
    sub = (
        db.session.query(
            StockLedger.item_id,
            StockLedger.item_code,
            StockLedger.location_id,
            sqlfunc.max(StockLedger.id).label("max_id"),
        )
        .filter(
            StockLedger.is_reversal == False,
            StockLedger.project_code == project_code,
            StockLedger.transaction_date <= closing_date,
        )
        .group_by(StockLedger.item_id, StockLedger.item_code, StockLedger.location_id)
        .subquery()
    )

    rows = (
        db.session.query(
            StockLedger.item_id,
            StockLedger.item_code,
            StockLedger.location_id,
            StockLedger.running_qty,
            StockLedger.running_value,
        )
        .join(sub, StockLedger.id == sub.c.max_id)
        .filter(StockLedger.running_qty > 0)
        .all()
    )

    # Enrich with item + CC info
    item_codes = list({r.item_code for r in rows if r.item_code})
    item_map = {}
    if item_codes:
        for i in db.session.query(Item).options(joinedload(Item.unit)).filter(Item.item_code.in_(item_codes)).all():
            item_map[i.item_code] = i

    cc_ids = list({item_map[c].cc_code_id for c in item_codes if c in item_map and item_map[c].cc_code_id})
    cc_map = {}
    if cc_ids:
        for cc in db.session.query(CCCode).filter(CCCode.id.in_(cc_ids)).all():
            cc_map[cc.id] = cc

    # Create master
    master = ClosingStockMaster(
        closing_date=closing_date,
        financial_year_id=financial_year_id,
        project_code=project_code,
        description=description or f"Closing Stock as on {closing_date}",
        status="Draft",
        created_by=user_id,
    )
    db.session.add(master)
    db.session.flush()

    total_value = Decimal("0")
    total_items = 0

    for r in rows:
        rq = Decimal(str(r.running_qty or 0))
        rv = Decimal(str(r.running_value or 0))
        if rq <= 0:
            continue

        wac = (rv / rq).quantize(Decimal("0.01")) if rq > 0 else Decimal("0")
        m = item_map.get(r.item_code)
        cc_id = m.cc_code_id if m else None
        cc = cc_map.get(cc_id) if cc_id else None

        item_entry = ClosingStockItem(
            closing_stock_id=master.id,
            item_id=r.item_id,
            item_code=r.item_code,
            item_name=m.item_name if m else None,
            unit=m.unit.unit_name if m and m.unit else None,
            cc_code=cc.cc_code if cc else None,
            cc_name=cc.cc_name if cc else None,
            location_id=r.location_id,
            closing_qty=rq,
            wac_rate=wac,
            closing_value=rv,
        )
        db.session.add(item_entry)
        total_value += rv
        total_items += 1

    master.total_items = total_items
    master.total_value = total_value
    db.session.commit()

    return res("Closing stock created successfully", {
        "id": master.id,
        "totalItems": total_items,
        "totalValue": float(total_value),
    }, 201)


def finalize_closing_stock(closing_stock_id, user_id):
    from app.models.closingStock import ClosingStockMaster

    master = ClosingStockMaster.query.get(closing_stock_id)
    if not master:
        return res("Closing stock not found", None, 404)
    if master.status == "Finalized":
        return res("Closing stock is already finalized", None, 400)

    master.status = "Finalized"
    master.finalized_by = user_id
    master.finalized_at = datetime.utcnow()
    db.session.commit()

    return res("Closing stock finalized", {"id": master.id}, 200)


def delete_closing_stock(closing_stock_id):
    from app.models.closingStock import ClosingStockMaster

    master = ClosingStockMaster.query.get(closing_stock_id)
    if not master:
        return res("Closing stock not found", None, 404)
    if master.status == "Finalized":
        return res("Cannot delete a finalized closing stock", None, 400)

    db.session.delete(master)
    db.session.commit()
    return res("Closing stock deleted", None, 200)

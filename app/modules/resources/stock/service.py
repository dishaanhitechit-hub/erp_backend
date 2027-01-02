from app.utils.pagination import set_pagination
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from collections import defaultdict
from sqlalchemy import func
from sqlalchemy.orm import joinedload
from app.utils.row_lock import locked
from app.extensions import db

from app.models.grnMaster import GrnMaster, GrnItem
from app.models.ginMaster import GinMaster, GinItem
from app.models.orderMaster import OrderItem
from app.models.item import Item
from app.models.asset import Asset
from app.models.cc_code import CCCode
from app.models.stockLedger import StockLedger
from app.response import res


def _fmt_date(d):
    if d is None:
        return None
    return d.strftime("%Y-%m-%d")


# ══════════════════════════════════════════════════════════════════
# STOCK LIST  —  grouped by CC Code
# ══════════════════════════════════════════════════════════════════

OTHER_STOCK_SOURCES = {            # stock moved without a GRN / GIN of this project
    "asset_receipt":     "Loan receipt",
    "asset_loan_return": "Loan return",
}


def _grn_movements(project_code):
    """
    Approved GRN lines of a project, one row per line.
    Value = what the line added to stock (stock ledger); a line that has no
    stock-ledger row yet falls back to order rate × qty (0 for material that
    is not our cost: customer-supplied / returnable).
    """
    code_col = func.coalesce(OrderItem.item_code, GrnItem.item_code)
    category = func.replace(func.coalesce(GrnMaster.received_category, ""), " ", "_")
    by_rate = GrnItem.current_received_qty * db.case(
        (category.in_(["Customer_Supply_Order", "Returnable_Inventory"]), 0),
        else_=func.coalesce(OrderItem.rate, 0))
    cols = {
        "code":     code_col,
        "asset":    OrderItem.asset_code,
        "is_asset": func.coalesce(OrderItem.is_asset, False),
        "qty":      func.coalesce(GrnItem.current_received_qty, 0),
        "amount":   func.coalesce(StockLedger.amount, by_rate, 0),
        "date":     GrnMaster.grn_date,
    }
    base = (db.session.query(GrnItem)
            .join(GrnMaster, GrnMaster.id == GrnItem.grn_id)
            .outerjoin(OrderItem, OrderItem.id == GrnItem.order_item_id)
            .outerjoin(StockLedger, db.and_(StockLedger.source_type == "grn",
                                            StockLedger.source_id == GrnMaster.id,
                                            StockLedger.source_line_id == GrnItem.id,
                                            StockLedger.is_reversal.is_(False)))
            .filter(GrnMaster.project_code == project_code, GrnMaster.workflow_status == "Approved",
                    db.or_(code_col.isnot(None), OrderItem.asset_code.isnot(None))))
    return base, cols


def _gin_movements(project_code):
    """Approved GIN lines of a project — issued against a PO line or straight
    from stock (Project Consumption …) — valued at what left the stock ledger."""
    cols = {
        "code":     db.case((GinItem.order_item_id.isnot(None), OrderItem.item_code), else_=Item.item_code),
        "asset":    OrderItem.asset_code,
        "is_asset": func.coalesce(OrderItem.is_asset, False),
        "qty":      func.coalesce(GinItem.issue_qty, 0),
        "amount":   func.coalesce(-StockLedger.amount, GinItem.issue_qty * func.coalesce(OrderItem.rate, GinItem.rate), 0),
        "date":     GinMaster.gin_date,
    }
    base = (db.session.query(GinItem)
            .join(GinMaster, GinMaster.id == GinItem.gin_id)
            .outerjoin(OrderItem, OrderItem.id == GinItem.order_item_id)
            .outerjoin(Item, Item.id == GinItem.item_id)
            .outerjoin(StockLedger, db.and_(StockLedger.source_type == "gin",
                                            StockLedger.source_id == GinMaster.id,
                                            StockLedger.source_line_id == GinItem.id,
                                            StockLedger.is_reversal.is_(False)))
            .filter(GinMaster.project_code == project_code, GinMaster.workflow_status == "Approved",
                    db.or_(GinItem.order_item_id.isnot(None), GinItem.item_id.isnot(None))))
    return base, cols


def _other_movements(project_code):
    """Inter-project loan movements of items (stock ledger only)."""
    return StockLedger.query.filter(StockLedger.project_code == project_code,
                                    StockLedger.source_type.in_(list(OTHER_STOCK_SOURCES)),
                                    StockLedger.item_code.isnot(None))


def get_stock_list(project_code, item_category=None, page=1, limit=10, cc_codes=None, as_of_date=None):
    """Received − issued = stock of every item, up to `as_of_date` when given."""
    totals = {}      # (item code, asset code, is asset) → [received qty, value, issued qty, value]

    def add(base, cols, category_col, at):
        if item_category:
            base = base.filter(category_col == item_category)
        if as_of_date:
            base = base.filter(cols["date"] <= as_of_date)
        rows = base.with_entities(cols["code"], cols["asset"], cols["is_asset"],
                                  func.sum(cols["qty"]), func.sum(cols["amount"])) \
                   .group_by(cols["code"], cols["asset"], cols["is_asset"]).all()
        for code, asset, is_asset, qty, amount in rows:
            key = (code, asset, True) if is_asset else (code, None, False)
            if not (asset if is_asset else code):
                continue
            t = totals.setdefault(key, [Decimal("0")] * 4)
            t[at] += Decimal(str(qty or 0))
            t[at + 1] += Decimal(str(amount or 0))

    add(*_grn_movements(project_code), GrnMaster.item_category, 0)
    add(*_gin_movements(project_code), GinMaster.item_category, 2)
    if not item_category:          # a loan carries no item category
        q = _other_movements(project_code)
        if as_of_date:
            q = q.filter(StockLedger.transaction_date <= as_of_date)
        for code, qty, amount in (q.with_entities(StockLedger.item_code, func.sum(StockLedger.quantity),
                                                  func.sum(StockLedger.amount))
                                  .group_by(StockLedger.item_code, StockLedger.source_type).all()):
            t = totals.setdefault((code, None, False), [Decimal("0")] * 4)
            qty, amount = Decimal(str(qty or 0)), Decimal(str(amount or 0))
            at, sign = (0, 1) if qty >= 0 else (2, -1)
            t[at] += qty * sign
            t[at + 1] += amount * sign

    if not totals:
        return res("Stock list fetched", [], 200)

    normal_codes = [k[0] for k in totals if not k[2]]
    asset_codes  = [k[1] for k in totals if k[2]]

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

    for (item_code, asset_code, is_asset), (receivedQty, receivedAmt, issuedQty, issuedAmt) in totals.items():
        if is_asset:
            code      = asset_code
            master    = asset_map.get(code)
            item_name = master.asset_name if master else None
        else:
            code      = item_code
            master    = item_map.get(code)
            item_name = master.item_name if master else None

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
            "isAsset":        is_asset,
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
                       grn_page=1, gin_page=1, entries_limit=10, newest_first=False):

    ZERO = Decimal("0")

    def rows_of(base, cols, *extra):
        """Every approved line of the item up to `to_date` (what is before
        `from_date` makes the opening stock)."""
        q = (base.filter(cols["asset"] == item_code, cols["is_asset"].is_(True)) if is_asset
             else base.filter(cols["code"] == item_code, cols["is_asset"].is_(False)))
        if to_date:
            q = q.filter(cols["date"] <= to_date)
        return q.with_entities(cols["date"].label("date"), cols["qty"].label("qty"),
                               cols["amount"].label("amount"), *extra).order_by(cols["date"]).all()

    day = lambda d: d.strftime("%Y-%m-%d") if hasattr(d, "strftime") else str(d or "")[:10]
    start = day(from_date) if from_date else None
    opening = [ZERO, ZERO]
    grn_entries, gin_entries = [], []
    received, issued = [ZERO, ZERO], [ZERO, ZERO]

    def take(row_date, qty, amount, sign, entry):
        qty, amount = Decimal(str(qty or 0)), Decimal(str(amount or 0))
        if start and day(row_date) < start:
            opening[0] += sign * qty
            opening[1] += sign * amount
            return
        total = received if sign > 0 else issued
        total[0] += qty
        total[1] += amount
        (grn_entries if sign > 0 else gin_entries).append({
            **entry, ("receivedQty" if sign > 0 else "issuedQty"): float(qty),
            "rate": float((amount / qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if qty else 0.0,
            "amount": float(amount),
        })

    for r in rows_of(*_grn_movements(project_code), GrnMaster.id.label("doc_id"), GrnMaster.grn_no.label("doc_no"),
                     GrnItem.store_location.label("place")):
        take(r.date, r.qty, r.amount, 1, {"grnId": r.doc_id, "grnNo": r.doc_no, "grnDate": _fmt_date(r.date),
                                          "storeLocation": r.place})
    for r in rows_of(*_gin_movements(project_code), GinMaster.id.label("doc_id"), GinMaster.gin_no.label("doc_no"),
                     GinItem.item_used_location.label("place")):
        take(r.date, r.qty, r.amount, -1, {"ginId": r.doc_id, "ginNo": r.doc_no, "ginDate": _fmt_date(r.date),
                                           "useLocation": r.place})
    if not is_asset:
        q = _other_movements(project_code).filter(StockLedger.item_code == item_code)
        if to_date:
            q = q.filter(StockLedger.transaction_date <= to_date)
        for m in q.order_by(StockLedger.transaction_date, StockLedger.id):
            label = OTHER_STOCK_SOURCES[m.source_type] + (" (cancelled)" if m.is_reversal else "")
            if m.quantity >= 0:
                take(m.transaction_date, m.quantity, m.amount, 1, {
                    "grnId": None, "grnNo": label, "grnDate": _fmt_date(m.transaction_date),
                    "storeLocation": m.location_id})
            else:
                take(m.transaction_date, -m.quantity, -m.amount, -1, {
                    "ginId": None, "ginNo": label, "ginDate": _fmt_date(m.transaction_date),
                    "useLocation": m.location_id})
        grn_entries.sort(key=lambda e: e["grnDate"] or "")
        gin_entries.sort(key=lambda e: e["ginDate"] or "")
    # one date-wise ledger of both, each row with the stock left after it
    merged = sorted([{"type": "GRN", "date": e["grnDate"], "no": e["grnNo"], "docId": e["grnId"], "qtyIn": e["receivedQty"],
                      "qtyOut": 0.0, "rate": e["rate"], "amount": e["amount"], "storeLocation": e["storeLocation"],
                      "useLocation": None} for e in grn_entries]
                    + [{"type": "GIN", "date": e["ginDate"], "no": e["ginNo"], "docId": e["ginId"], "qtyIn": 0.0,
                        "qtyOut": e["issuedQty"], "rate": e["rate"], "amount": e["amount"], "storeLocation": None,
                        "useLocation": e["useLocation"]} for e in gin_entries],
                    key=lambda e: (e["date"] or "", e["type"] == "GIN"))
    qty_left, amount_left = float(opening[0]), float(opening[1])
    for e in merged:
        qty_left += e["qtyIn"] - e["qtyOut"]
        amount_left += e["amount"] if e["type"] == "GRN" else -e["amount"]
        e["balQty"], e["balAmt"] = round(qty_left, 3), round(amount_left, 2)
    total_received_qty, total_received_amt = received
    total_issued_qty, total_issued_amt = issued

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
            # stock at the end of the period = opening + received − issued
            "openingQty":          float(opening[0]),
            "openingAmount":       float(opening[1]),
            "stockQty":            float(opening[0] + total_received_qty - total_issued_qty),
            "stockAmount":         float(opening[1] + total_received_amt - total_issued_amt),
        },
        "ledger":     _paginate(merged[::-1] if newest_first else merged, grn_page, entries_limit),
        "grnEntries": _paginate(grn_entries, grn_page, entries_limit),
        "ginEntries": _paginate(gin_entries, gin_page, entries_limit),
    }


def get_stock_item_movements(project_code, item_code, is_asset=False, from_date=None, to_date=None, page=1, limit=50):
    """One page of the date-wise ledger of an item, newest first, each row with the stock left after it
    (phone app: more rows while scrolling, no upper limit)."""
    d = _build_item_detail(project_code, item_code, is_asset, from_date, to_date, page, 1, limit, newest_first=True)
    total = d["ledger"]["total"]
    set_pagination(total, page, limit)
    # a page past the end is empty, not the last one again
    entries = d["ledger"]["entries"] if (page - 1) * limit < total else []
    return res("Stock movements fetched", {"summary": d["summary"], "rows": entries}, 200)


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

def _stock_in_hand(project_code, as_of_date):
    """
    Stock in hand from the shared valuation (accounting/closing_stock.py) —
    the same figure the Balance Sheet shows on STIH. Item name and unit come
    with it (one batched lookup), so no further queries are needed.
    """
    from app.modules.finance.accounting.closing_stock import stock_items
    return stock_items(as_of_date, project_code, include_zero_value=True)


def _batches_in_stock(project_code):
    """{(item code, location): [batch with quantity left]}, oldest first, for a whole project."""
    from app.models.stockLedger import StockBatch
    from app.modules.finance.accounting.stock_ledger_service import batch_balances, batch_out
    rows = (StockBatch.query.filter_by(project_code=project_code, is_reversed=False)
            .order_by(StockBatch.receipt_date, StockBatch.id).all())
    left = batch_balances(rows)
    out = defaultdict(list)
    for b in rows:
        qty, value = left[b.id]
        if qty > 0:
            out[(b.item_code, b.location_id)].append(batch_out(b, qty, value))
    return out


def get_stock_ledger_summary(project_code, as_of_date=None):
    items = _stock_in_hand(project_code, as_of_date)
    if not items:
        return res("Stock ledger summary fetched", [], 200)

    # batches are known as they are now, so a past date is shown without them
    today = not as_of_date or str(as_of_date)[:10] >= date.today().isoformat()
    in_stock = _batches_in_stock(project_code) if today else {}

    groups = {}
    for r in items:
        rq, rv = Decimal(str(r["qty"])), r["value"]
        g = groups.setdefault(r["ccCode"], {"ccCode": r["ccCode"], "ccName": r["ccName"],
                                            "totalValue": Decimal("0"), "items": []})
        g["totalValue"] += rv
        batches = list(in_stock.get((r["itemCode"], r["locationId"]), []))
        old = float(rq) - sum(b["qty"] for b in batches)
        if today and old > 0.0005:                    # received before batches began
            batches.insert(0, {"batchId": None, "batchNo": "Old stock", "supplierBatchNo": None,
                               "qty": round(old, 3), "isStock": True})
        g["items"].append({
            "batches": batches,
            "itemId": r["itemId"],
            "itemCode": r["itemCode"],
            "itemName": r["itemName"],
            "unit": r["unit"],
            "locationId": r["locationId"],
            "closingQty": float(rq),
            "wacRate": float((rv / rq).quantize(Decimal("0.01"))) if rq > 0 else 0.0,
            "closingValue": float(rv),
        })

    result = []
    for sl, gdata in enumerate(groups.values(), start=1):
        result.append({
            "slNo": sl,
            "ccCode": gdata["ccCode"],
            "ccName": gdata["ccName"],
            "totalValue": float(gdata["totalValue"]),
            "items": [{"slNo": f"{sl}.{i}", **item} for i, item in enumerate(gdata["items"], start=1)],
        })
    return res("Stock ledger summary fetched", result, 200)


# ══════════════════════════════════════════════════════════════════
# STOCK LEDGER MOVEMENTS  —  chronological entries for one item
# ══════════════════════════════════════════════════════════════════

def get_stock_ledger_movements(project_code, item_code, location_id=None,
                                from_date=None, to_date=None, page=1, limit=50):
    """
    Every receipt / issue of one ITEM (all POs) at a location, with the
    running qty / value / WAC computed here from the movements in date order
    (per location), so backdated or cancelled entries can never show a stale
    or per-PO-line balance. Entries before from_date form the opening.
    """
    from app.models.stockLedger import StockLedger

    q = (StockLedger.query
         .filter(StockLedger.project_code == project_code, StockLedger.item_code == item_code)
         .order_by(StockLedger.transaction_date.asc(), StockLedger.id.asc()))
    if location_id:
        q = q.filter(StockLedger.location_id == location_id)
    if to_date:
        q = q.filter(StockLedger.transaction_date <= to_date)

    run = {}                       # location → [qty, value]
    rows, opening = [], {}
    for e in q.all():
        r = run.setdefault(e.location_id, [Decimal("0"), Decimal("0")])
        r[0] += Decimal(str(e.quantity or 0))
        r[1] += Decimal(str(e.amount or 0))
        if from_date and str(e.transaction_date) < str(from_date):
            opening[e.location_id] = (r[0], r[1])
            continue
        rows.append((e, r[0], r[1]))

    total = len(rows)
    total_pages = max(1, -(-total // limit))
    page = max(1, min(page, total_pages))
    page_rows = rows[(page - 1) * limit: page * limit]

    master = (db.session.query(Item).options(joinedload(Item.unit))
              .filter(Item.item_code == item_code).first())

    from app.modules.finance.accounting.stock_ledger_service import batches_of_entries
    entry_batches = batches_of_entries([e for e, _, _ in page_rows])
    movements = []
    for (e, rq, rv), batches in zip(page_rows, entry_batches):
        qty = float(e.quantity or 0)
        movements.append({
            "id": e.id,
            "date": _fmt_date(e.transaction_date),
            "sourceType": e.source_type,
            "sourceId": e.source_id,
            "type": "GRN" if qty > 0 else "GIN",
            "qty": abs(qty),
            "inQty": qty if qty > 0 else 0.0,
            "outQty": -qty if qty < 0 else 0.0,
            "rate": float(e.rate or 0),
            "amount": float(e.amount or 0),
            "runningQty": float(rq),
            "runningValue": float(rv),
            "wacRate": float((rv / rq).quantize(Decimal("0.01"))) if rq > 0 else 0,
            "locationId": e.location_id,
            "isReversal": e.is_reversal,
            "batches": batches,
        })

    return res("Stock ledger movements fetched", {
        "item": {
            "itemCode": item_code,
            "itemName": master.item_name if master else None,
            "unit": master.unit.unit_name if master and master.unit else None,
        },
        "opening": [{"locationId": k, "qty": float(v[0]), "value": float(v[1])} for k, v in opening.items()],
        "pagination": {"currentPage": page, "totalPages": total_pages, "total": total, "limit": limit},
        "movements": movements,
    }, 200)


def get_stock_batches(project_code, item_code=None, item_id=None, location_id=None, order_item_id=None):
    """
    Stock left, batch by batch, in the order it would be issued: old stock
    (received before batches began) first, then by receipt date. With
    order_item_id (return to the vendor) that PO line's own receipts come first.
    Without location_id every location is listed.
    """
    from app.models.stockLedger import StockLedger
    from app.modules.finance.accounting.stock_ledger_service import batch_out, stock_layers, stock_ledger_key

    item_ids = [stock_ledger_key(order_item_id, item_id)] if (item_id or order_item_id) else [
        r[0] for r in db.session.query(StockLedger.item_id).filter(
            StockLedger.project_code == project_code, StockLedger.item_code == item_code).distinct()]
    out = []
    for iid in item_ids:
        locations = [location_id] if location_id else [r[0] for r in db.session.query(StockLedger.location_id).filter(
            StockLedger.project_code == project_code, StockLedger.item_id == iid).distinct()]
        for loc in sorted(locations, key=lambda x: x or ""):
            layers, _ = stock_layers(iid, project_code, loc)
            if order_item_id:
                layers.sort(key=lambda x: x[0] is None or x[0].order_item_id != order_item_id)
            for b, q, v in layers:
                out.append({**batch_out(b, q, v), "free": float(q), "value": float(v), "locationId": loc,
                            "qtyReceived": float(b.qty_received) if b else None,
                            "sameOrder": bool(b and order_item_id and b.order_item_id == order_item_id),
                            "units": [], "untagged": 0})
    return res("Stock batches fetched", {"trackingMode": "STOCK", "batches": out,
                                         "totalFree": sum(b["free"] for b in out)}, 200)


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
    Snapshot stock in hand as of closing_date — the same valuation the
    Balance Sheet counts as Closing Stock — and store it as a ClosingStock record.
    """
    from app.models.closingStock import ClosingStockMaster, ClosingStockItem
    from app.models.accounting import FinancialYear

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

    # Same valuation as the Balance Sheet's Closing Stock
    items = _stock_in_hand(project_code, closing_date)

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

    for r in items:
        rq, rv = Decimal(str(r["qty"])), r["value"]
        if rq <= 0:
            continue
        db.session.add(ClosingStockItem(
            closing_stock_id=master.id,
            item_id=r["itemId"],
            item_code=r["itemCode"],
            item_name=r["itemName"],
            unit=r["unit"],
            cc_code=r["ccCode"],
            cc_name=r["ccName"],
            location_id=r["locationId"],
            closing_qty=rq,
            wac_rate=(rv / rq).quantize(Decimal("0.01")),
            closing_value=rv,
        ))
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

    master = locked(ClosingStockMaster, closing_stock_id)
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

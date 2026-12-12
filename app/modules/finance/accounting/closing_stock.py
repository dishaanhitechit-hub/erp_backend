"""
Closing stock under cost-on-receipt (periodic inventory).

A GRN charges material straight to its cost CC (Dr DRMC… / Cr GRNC), so
material still lying at site is not in any ledger account. Every report
therefore values it from the stock ledger (received − issued, at weighted
average cost) and brings it back — the standard periodic treatment:

    Material consumed = opening stock + material received − closing stock
    P&L   : + opening stock (as at the day before from_date)
            − closing stock (as at to_date)
    BS    : closing stock = current asset; the same amount raises the
            Profit & Loss A/c, so the Balance Sheet still balances.

Only stock whose item cost CC is a P&L (expense) CC is counted: an item
charged to a Balance Sheet CC (a capital item) is already an asset there.
Nothing is posted — the valuation always follows the stock ledger.
"""
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import func, or_

from app.extensions import db


def closing_stock_active():
    """Stock is valued at period end whenever material is expensed on receipt."""
    from .perpetual_inventory_config import PERPETUAL_INVENTORY_ENABLED, material_cost_on_receipt
    return (not PERPETUAL_INVENTORY_ENABLED) or material_cost_on_receipt()


def _on_hand(as_of, project_code):
    """
    [(item_id, item_code, item_description, project_code, location_id, qty, value)]
    per stock position (item, project, location) as at as_of, qty > 0.
    item_id is the item master id (or, for a legacy row, whatever it was keyed by).

    Summed from the movements themselves (Σ quantity, Σ amount up to as_of)
    rather than read from the stored running_qty / running_value, so a
    backdated or cancelled GRN / GIN can never leave a stale balance here.
    """
    from app.models.stockLedger import StockLedger as SL
    # one position per ITEM (code) / project / location — also merges rows
    # still keyed by a PO line from before stock was kept per item master
    item_key = func.coalesce(SL.item_code, func.cast(SL.item_id, db.String))
    q = db.session.query(
        func.max(SL.item_id).label("item_id"), func.max(SL.item_code).label("item_code"),
        func.max(SL.item_description).label("item_description"),
        SL.project_code, SL.location_id,
        func.sum(SL.quantity).label("running_qty"),
        func.sum(SL.amount).label("running_value"),
    )
    if project_code:
        q = q.filter(SL.project_code == project_code)
    if as_of:
        q = q.filter(SL.transaction_date <= as_of)
    return (q.group_by(item_key, SL.project_code, SL.location_id)
            .having(func.sum(SL.quantity) > 0).all())


def _item_cost_cc(item_codes):
    """
    One query for the items + one for their CCs:
    ({item_code: (cc_id, cc_code, cc_name, is_pl)}, drmc, {item_code: (item_name, unit)}).
    Items with no CC → DRMC.
    """
    from app.models.item import Item
    from app.models.unit import Unit
    from app.models.cc_code import CCCode
    from app.models.category_group import GroupMaster
    pairs, names = {}, {}
    if item_codes:
        for code, cc_id, name, unit in (db.session.query(Item.item_code, Item.cc_code_id, Item.item_name, Unit.unit_name)
                                        .outerjoin(Unit, Unit.id == Item.unit_id)
                                        .filter(Item.item_code.in_(list(item_codes))).all()):
            pairs[code] = cc_id
            names[code] = (name, unit)
    cc_ids = {v for v in pairs.values() if v}
    ccs = (db.session.query(CCCode, GroupMaster.head_under)
           .outerjoin(GroupMaster, GroupMaster.id == CCCode.group_id)
           .filter(or_(CCCode.id.in_(list(cc_ids) or [-1]), CCCode.cc_code == "DRMC")).all())
    info = {cc.id: (cc.id, cc.cc_code, cc.cc_name,
                    bool(cc.pl_linked) or head == "Profit & Loss") for cc, head in ccs}
    drmc = next((v for v in info.values() if v[1] == "DRMC"), (None, "DRMC", "Material", True))
    return {code: info.get(pairs.get(code), drmc) for code in item_codes}, drmc, names


def stock_items(as_of, project_code=None, include_zero_value=False):
    """
    Item-wise stock in hand — THE one valuation used everywhere: inventory
    Stock Ledger / Closing Stock screens, P&L and Balance Sheet.
    Items charged to a fixed-asset (Balance Sheet) CC are not stock — they
    are fixed assets, tracked in P&M Inventory.
    """
    rows = _on_hand(as_of, project_code)
    cc_of, drmc, names = _item_cost_cc({r.item_code for r in rows if r.item_code})
    out = []
    for r in rows:
        if not r.item_code:          # a fixed-asset receipt (asset code, no item) is not stock
            continue
        cc = cc_of.get(r.item_code, drmc)
        val = Decimal(str(r.running_value or 0))
        # zero-value stock (customer-supplied material) has no value for the
        # accounts but is still on hand: the inventory screens list it
        if not cc[3] or val < 0 or (val == 0 and not include_zero_value):
            continue
        name, unit = names.get(r.item_code, (None, None))
        out.append({"itemId": getattr(r, "item_id", None), "locationId": getattr(r, "location_id", None),
                    "itemCode": r.item_code, "itemName": name or r.item_description, "unit": unit,
                    "description": r.item_description,
                    "projectCode": r.project_code, "qty": float(r.running_qty or 0),
                    "value": val, "ccId": cc[0], "ccCode": cc[1], "ccName": cc[2]})
    return out


def stock_narration(label, it):
    """'Closing stock: CEM001 — Cement OPC 53 · 120 Bag at site (location L1)'"""
    qty = f'{it["qty"]:g}' + (f' {it["unit"]}' if it.get("unit") else "")
    loc = f' (location {it["locationId"]})' if it.get("locationId") else ""
    return f'{label}: {it["itemCode"] or "—"} — {it.get("itemName") or "item"} · {qty} at site{loc}'


def stock_by_cc(as_of, project_code=None):
    """{cc_code: value} of closing stock as at as_of."""
    by = {}
    for r in stock_items(as_of, project_code):
        by[r["ccCode"]] = by.get(r["ccCode"], Decimal("0")) + r["value"]
    return by


def stock_total(as_of, project_code=None):
    return sum(stock_by_cc(as_of, project_code).values(), Decimal("0"))


def opening_date(from_date):
    return from_date - timedelta(days=1) if from_date else None


def period_stock(from_date, to_date, project_code=None):
    """(opening_by_cc, closing_by_cc) for a P&L period. No from_date → the
    period starts with the first transaction, so opening stock is 0."""
    opening = stock_by_cc(opening_date(from_date), project_code) if from_date else {}
    return opening, stock_by_cc(to_date, project_code)

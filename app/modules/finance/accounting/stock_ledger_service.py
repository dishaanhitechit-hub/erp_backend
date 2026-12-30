"""
Stock Ledger Service — C5 + C7 + C8.

Provides:
  - post_stock_entry()   — records a stock-in or stock-out entry
  - reverse_stock_entry() — creates a reversal entry (quantity negated)
  - get_wac()            — returns current WAC rate for (project, location, item)
  - recalculate_running_balances() — forward-recalculate from a correction point

Costing level: Project + Stock Location + Item  (as per C7 requirement).
GIN rate = the purchase rate of the batches it takes (see "Batches" below);
WAC = running_value / running_qty stays the average shown in reports, and the
rate of stock received before batches began.

Must be called INSIDE an active db.session (after flush, before commit).
Requires the stock_ledger table to exist in the database.
"""

from decimal import Decimal, ROUND_HALF_UP
from datetime import date as date_type

from app.extensions import db
from app.models.stockLedger import StockBatch, StockBatchIssue, StockLedger
from app.models.orderMaster import OrderItem
from app.models.accounting import FinancialYear


class StockLedgerError(Exception):
    pass


def _d(val):
    if val is None:
        return Decimal("0")
    return Decimal(str(val))


def _resolve_fy(txn_date):
    if not isinstance(txn_date, date_type):
        return None
    fy = FinancialYear.query.filter(
        FinancialYear.start_date <= txn_date,
        FinancialYear.end_date >= txn_date,
    ).first()
    return fy.id if fy else None


def _already_posted(source_type, source_id, source_line_id):
    return StockLedger.query.filter_by(
        source_type=source_type,
        source_id=source_id,
        source_line_id=source_line_id,
        is_reversal=False,
    ).first()


def _latest_running(item_id, project_code, location_id, before_date=None, before_id=None):
    """
    Get the most recent stock ledger entry for (item, project, location)
    to read running_qty and running_value.
    """
    q = StockLedger.query.filter_by(
        item_id=item_id,
        project_code=project_code,
        location_id=location_id,
    )
    if before_date:
        q = q.filter(StockLedger.transaction_date <= before_date)
    if before_id:
        q = q.filter(StockLedger.id < before_id)
    return q.order_by(
        StockLedger.transaction_date.desc(),
        StockLedger.id.desc(),
    ).first()


# ─────────────────────────────────────────────────────────────────
# C5: Post stock entry
# ─────────────────────────────────────────────────────────────────

def post_stock_entry(
    source_type,
    source_id,
    source_line_id,
    transaction_date,
    item_id,
    item_code,
    project_code,
    location_id,
    quantity,
    rate,
    user_id=None,
    item_description=None,
    supplier_batch_no=None,
    order_item_id=None,
    batch_id=None,
    at_batch_rate=False,
):
    """
    Record a stock movement.

    quantity > 0 → stock IN  (GRN)
    quantity < 0 → stock OUT (GIN)
    rate: for GRN = PO rate; for GIN see at_batch_rate

    Stock IN makes a batch (supplier_batch_no / order_item_id are kept on it).
    Stock OUT takes from batches: batch_id, else that order_item_id's own
    receipts, then oldest first. at_batch_rate=True values the row at what was
    taken (rate is then only used when the position has no batches at all);
    False keeps the given rate (item loans: both projects must use one rate).

    Returns the created StockLedger row or None if already posted.
    """
    if _already_posted(source_type, source_id, source_line_id):
        return None

    qty = _d(quantity)
    unit_rate = _d(rate)
    amt = (qty * unit_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    taken = []
    if qty < 0:
        _lock_position(item_id, project_code, location_id)
        taken = plan_issue(item_id, project_code, location_id, -qty, batch_id=batch_id,
                           order_item_id=order_item_id, old_rate=unit_rate,
                           prefer_rate=None if at_batch_rate else unit_rate)
        if at_batch_rate:
            amt = -sum((v for _, _, v in taken), Decimal("0"))
            unit_rate = (amt / qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    # Balance as at this entry's date (a backdated entry must not start from
    # a later balance); later entries are rolled forward below.
    prev = _latest_running(item_id, project_code, location_id, before_date=transaction_date)
    prev_qty = _d(prev.running_qty) if prev else Decimal("0")
    prev_val = _d(prev.running_value) if prev else Decimal("0")

    # An issue that empties the position takes the whole value left on it: the
    # average rate has two decimals, so qty × rate would leave a few paise or
    # rupees of value on zero quantity.
    if qty < 0 and prev_qty == -qty and 0 < abs(prev_val + amt) <= abs(qty) * Decimal("0.01"):
        amt = -prev_val

    running_qty = prev_qty + qty
    running_value = prev_val + amt

    entry = StockLedger(
        transaction_date=transaction_date,
        financial_year_id=_resolve_fy(transaction_date),
        source_type=source_type,
        source_id=source_id,
        source_line_id=source_line_id,
        item_id=item_id,
        item_code=item_code,
        item_description=item_description,
        project_code=project_code,
        location_id=location_id,
        quantity=qty,
        rate=unit_rate,
        amount=amt,
        running_qty=running_qty,
        running_value=running_value,
        is_reversal=False,
        created_by=user_id,
    )
    if any(b for b, _, _ in taken):
        entry.valuation_method = "BATCH"
    db.session.add(entry)
    db.session.flush()
    if qty > 0:
        _new_batch(entry, supplier_batch_no, order_item_id)
    for batch, q, v in taken:
        if batch is not None:
            db.session.add(StockBatchIssue(batch_id=batch.id, stock_entry_id=entry.id, qty=q, amount=v))
    db.session.flush()

    # Backdated: entries dated after this one carry balances without it
    later = StockLedger.query.filter(
        StockLedger.item_id == item_id,
        StockLedger.project_code == project_code,
        StockLedger.location_id == location_id if location_id is not None else StockLedger.location_id.is_(None),
        StockLedger.transaction_date > transaction_date,
    ).first()
    if later:
        recalculate_running_balances(item_id, project_code, location_id, from_date=transaction_date)

    return entry


# ─────────────────────────────────────────────────────────────────
# C5: Reverse stock entry
# ─────────────────────────────────────────────────────────────────

def reverse_stock_entry(source_type, source_id, user_id=None):
    """
    Create reversal entries for all stock lines of a source document.
    Uses SELECT FOR UPDATE to prevent duplicate reversals.
    Returns list of reversal StockLedger rows, or empty list.
    """
    originals = StockLedger.query.filter_by(
        source_type=source_type,
        source_id=source_id,
        is_reversal=False,
    ).with_for_update().all()

    if not originals:
        return []

    reversals = []
    for orig in originals:
        existing = StockLedger.query.filter_by(
            reversed_stock_entry_id=orig.id,
            is_reversal=True,
        ).first()
        if existing:
            continue
        used_batch = _reverse_batches(orig)

        rev_qty = -_d(orig.quantity)
        rev_amt = -_d(orig.amount)

        prev = _latest_running(
            orig.item_id, orig.project_code, orig.location_id
        )
        prev_qty = _d(prev.running_qty) if prev else Decimal("0")
        prev_val = _d(prev.running_value) if prev else Decimal("0")

        rev = StockLedger(
            transaction_date=orig.transaction_date,
            financial_year_id=orig.financial_year_id,
            source_type=source_type,
            source_id=source_id,
            source_line_id=orig.source_line_id,
            item_id=orig.item_id,
            item_code=orig.item_code,
            item_description=orig.item_description,
            project_code=orig.project_code,
            location_id=orig.location_id,
            quantity=rev_qty,
            rate=_d(orig.rate),
            amount=rev_amt,
            running_qty=prev_qty + rev_qty,
            running_value=prev_val + rev_amt,
            is_reversal=True,
            reversed_stock_entry_id=orig.id,
            created_by=user_id,
        )
        db.session.add(rev)
        reversals.append(rev)
        if used_batch is not None:
            db.session.flush()
            _take_back(rev, used_batch)

    if reversals:
        db.session.flush()
        items_to_recalc = {
            (r.item_id, r.project_code, r.location_id) for r in reversals
        }
        for item_id, project_code, location_id in items_to_recalc:
            recalculate_running_balances(
                item_id, project_code, location_id,
                from_date=reversals[0].transaction_date,
            )

    return reversals


# ─────────────────────────────────────────────────────────────────
# Batches: every receipt keeps its own rate
# ─────────────────────────────────────────────────────────────────

OLD_STOCK = "Old stock"          # received before batches began: one lot at its average rate
CENT = Decimal("0.01")
LOCK_BATCH_NO = 74_120_010
LOCK_POSITION = 74_120_011


def _num(q):
    return f"{_d(q).normalize():f}"


def _lock_position(item_id, project_code, location_id):
    """Two issues of the same stock queue up, so they cannot take the same quantity."""
    import zlib
    key = zlib.crc32(f"{item_id}|{project_code}|{location_id}".encode()) & 0x7FFFFFFF
    db.session.execute(db.text("SELECT pg_advisory_xact_lock(:a, :b)"), {"a": LOCK_POSITION, "b": key})


def _new_batch(entry, supplier_batch_no=None, order_item_id=None):
    from app.modules.asset_management.common import next_no
    is_grn = entry.source_type == "grn"
    batch = StockBatch(
        batch_no=next_no(StockBatch, "batch_no", "SB-", LOCK_BATCH_NO, width=6), stock_entry_id=entry.id,
        item_id=entry.item_id, item_code=entry.item_code, project_code=entry.project_code,
        location_id=entry.location_id, receipt_date=entry.transaction_date,
        supplier_batch_no=supplier_batch_no, order_item_id=order_item_id,
        grn_id=entry.source_id if is_grn else None, grn_item_id=entry.source_line_id if is_grn else None,
        qty_received=entry.quantity, rate=entry.rate, amount=entry.amount)
    db.session.add(batch)
    return batch


def batch_balances(batches):
    """{batch id: (qty left, value left)}"""
    ids = [b.id for b in batches]
    used = {r[0]: (_d(r[1]), _d(r[2])) for r in db.session.query(
        StockBatchIssue.batch_id, db.func.sum(StockBatchIssue.qty), db.func.sum(StockBatchIssue.amount))
        .filter(StockBatchIssue.batch_id.in_(ids), StockBatchIssue.is_reversed.is_(False))
        .group_by(StockBatchIssue.batch_id).all()} if ids else {}
    zero = (Decimal("0"), Decimal("0"))
    return {b.id: (_d(b.qty_received) - used.get(b.id, zero)[0], _d(b.amount) - used.get(b.id, zero)[1])
            for b in batches}


def stock_layers(item_id, project_code, location_id):
    """
    ([(batch, qty, value)], has_batches) with stock left at a position, in the order
    it is issued: old stock (batch None) first, then batches by receipt date.
    Old stock = the position's balance not covered by batches.
    """
    here = dict(item_id=item_id, project_code=project_code, location_id=location_id)
    batches = (StockBatch.query.filter_by(is_reversed=False, **here)
               .order_by(StockBatch.receipt_date, StockBatch.id).all())
    left = batch_balances(batches)
    tq, tv = (db.session.query(db.func.sum(StockLedger.quantity), db.func.sum(StockLedger.amount))
              .filter_by(**here).one())
    old_q = _d(tq) - sum((q for q, _ in left.values()), Decimal("0"))
    old_v = _d(tv) - sum((v for _, v in left.values()), Decimal("0"))
    layers = [(None, old_q, max(old_v, Decimal("0")))] if old_q > 0 else []
    layers += [(b, *left[b.id]) for b in batches if left[b.id][0] > 0]
    return layers, bool(batches)


def plan_issue(item_id, project_code, location_id, qty, batch_id=None, order_item_id=None,
               old_rate=None, prefer_rate=None):
    """
    [(batch or None, qty, value)] an issue of `qty` takes. batch_id: that batch only.
    order_item_id: a return to the vendor takes that PO line's own receipts first.
    prefer_rate: batches of this rate first (a loan going back at its own rate).
    More than the stock here: the rest is taken as old stock at old_rate, as before
    batches (the forms check the balance).
    """
    qty = _d(qty)
    layers, has_batches = stock_layers(item_id, project_code, location_id)
    if old_rate is None:
        old_rate = get_wac(item_id, project_code, location_id)
    old_rate = _d(old_rate)
    if batch_id:
        batch = StockBatch.query.get(batch_id)
        hit = next((x for x in layers if x[0] is not None and x[0].id == int(batch_id)), None)
        have = hit[1] if hit else Decimal("0")
        if have < qty:
            raise StockLedgerError(f"Batch {batch.batch_no if batch else batch_id} has only {_num(have)} left here; "
                                   f"{_num(qty)} needed")
        layers = [hit]
    elif not has_batches:
        return [(None, qty, (qty * old_rate).quantize(CENT, rounding=ROUND_HALF_UP))]
    elif order_item_id:
        layers.sort(key=lambda x: x[0] is None or x[0].order_item_id != int(order_item_id))
    elif prefer_rate is not None:
        layers.sort(key=lambda x: x[0] is None or _d(x[0].rate) != _d(prefer_rate).quantize(CENT))
    out, need = [], qty
    for batch, have, value in layers:
        if need <= 0:
            break
        take = min(need, have)
        out.append((batch, take, value if take == have
                    else (value * take / have).quantize(CENT, rounding=ROUND_HALF_UP)))
        need -= take
    if need > 0:
        out.append((None, need, (need * old_rate).quantize(CENT, rounding=ROUND_HALF_UP)))
    return out


def _reverse_batches(entry):
    """
    A cancelled issue gives its quantity back; a cancelled receipt closes its
    batch. A GRN whose batch was issued since is refused. Any other receipt (an
    item loan, where any lot of the item will do) returns its batch, and
    _take_back() then takes the quantity from whatever is in stock.
    """
    StockBatchIssue.query.filter_by(stock_entry_id=entry.id, is_reversed=False).update(
        {"is_reversed": True}, synchronize_session="fetch")
    batch = StockBatch.query.filter_by(stock_entry_id=entry.id, is_reversed=False).first()
    if not batch:
        return None
    used = (db.session.query(StockLedger).join(StockBatchIssue, StockBatchIssue.stock_entry_id == StockLedger.id)
            .filter(StockBatchIssue.batch_id == batch.id, StockBatchIssue.is_reversed.is_(False)).first())
    if not used:
        batch.is_reversed = True
        return None
    if entry.source_type == "grn":
        raise StockLedgerError(f"Batch {batch.batch_no} of {batch.item_code} was already issued on "
                               f"{_doc_label(used)}. Cancel that first.")
    return batch


def _take_back(rev, batch):
    """The reversal of a part-used receipt: what is left of its batch, then other stock."""
    need = -_d(rev.quantity)
    left, value = batch_balances([batch])[batch.id]
    rows = [(batch, min(left, need), value)] if left > 0 else []
    # the reversal row itself is already in the ledger: plan the rest against the batches only
    rest = need - sum((q for _, q, _ in rows), Decimal("0"))
    others = (StockBatch.query.filter_by(item_id=rev.item_id, project_code=rev.project_code,
                                         location_id=rev.location_id, is_reversed=False)
              .filter(StockBatch.id != batch.id).order_by(StockBatch.receipt_date, StockBatch.id).all())
    total = db.session.query(db.func.sum(StockLedger.quantity)).filter_by(
        item_id=rev.item_id, project_code=rev.project_code, location_id=rev.location_id).scalar()
    balances = batch_balances(others)
    # old stock covers what the batches do not have to
    rest = min(rest, max(sum((q for q, _ in balances.values()), Decimal("0")) - _d(total), Decimal("0")))
    for b in others:
        have, val = balances[b.id]
        if rest <= 0:
            break
        if have <= 0:
            continue
        take = min(rest, have)
        rows.append((b, take, val if take == have else (val * take / have).quantize(CENT, rounding=ROUND_HALF_UP)))
        rest -= take
    for b, q, v in rows:
        db.session.add(StockBatchIssue(batch_id=b.id, stock_entry_id=rev.id, qty=q, amount=v))
    db.session.flush()


def _doc_label(entry):
    if entry.source_type == "gin":
        from app.models.ginMaster import GinMaster
        gin = GinMaster.query.get(entry.source_id)
        return f"GIN {gin.gin_no if gin else entry.source_id}"
    return f"{entry.source_type.replace('_', ' ')} #{entry.source_id}"


def batch_out(batch, qty, value):
    """One batch (or old stock) for the screens."""
    rate = float((_d(value) / _d(qty)).quantize(Decimal("0.0001"))) if qty else 0.0
    if batch is None:
        return {"batchId": None, "batchNo": OLD_STOCK, "supplierBatchNo": None, "grnId": None,
                "receiptDate": None, "qty": float(qty), "unitCost": rate, "isStock": True}
    return {"batchId": batch.id, "batchNo": batch.batch_no, "supplierBatchNo": batch.supplier_batch_no,
            "grnId": batch.grn_id, "receiptDate": batch.receipt_date.isoformat(), "qty": float(qty),
            "unitCost": rate, "isStock": True}


def taken_by(source_type, source_id):
    """{source line id: [batch_out]} what the stock-out rows of a document took."""
    entries = StockLedger.query.filter(StockLedger.source_type == source_type, StockLedger.source_id == source_id,
                                       StockLedger.is_reversal.is_(False), StockLedger.quantity < 0).all()
    return {e.source_line_id: rows for e, rows in zip(entries, batches_of_entries(entries))}


def batches_of_entries(entries):
    """For each stock ledger row, the batches it made or took (old stock included)."""
    ids = [e.id for e in entries]
    if not ids:
        return []
    made = {b.stock_entry_id: b for b in StockBatch.query.filter(StockBatch.stock_entry_id.in_(ids)).all()}
    issues = {}
    for i, b in (db.session.query(StockBatchIssue, StockBatch).join(StockBatch, StockBatch.id == StockBatchIssue.batch_id)
                 .filter(StockBatchIssue.stock_entry_id.in_(ids)).order_by(StockBatchIssue.id).all()):
        issues.setdefault(i.stock_entry_id, []).append((b, _d(i.qty), _d(i.amount)))
    out = []
    for e in entries:
        rows = [(made[e.id], _d(e.quantity), _d(e.amount))] if e.id in made else list(issues.get(e.id, []))
        rest = abs(_d(e.quantity)) - sum((q for _, q, _ in rows), Decimal("0"))
        if rows and rest > 0:
            rows.insert(0, (None, rest, max(abs(_d(e.amount)) - sum((v for _, _, v in rows), Decimal("0")), Decimal("0"))))
        out.append([batch_out(*r) for r in rows])
    return out


# ─────────────────────────────────────────────────────────────────
# C7: Moving Weighted Average Cost
# ─────────────────────────────────────────────────────────────────

def get_wac(item_id, project_code, location_id, as_of=None):
    """
    Return the WAC rate for (item, project, location) — as at as_of when
    given (a GIN is valued at the average on its own date), else current.

    WAC = running_value / running_qty from the latest stock ledger entry.
    Returns Decimal("0") if no stock exists or running_qty <= 0.
    """
    latest = _latest_running(item_id, project_code, location_id, before_date=as_of)
    if not latest:
        return Decimal("0")
    rq = _d(latest.running_qty)
    rv = _d(latest.running_value)
    if rq <= 0:
        return Decimal("0")
    return (rv / rq).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def recalculate_running_balances(item_id, project_code, location_id, from_date=None):
    """
    Forward-recalculate running_qty and running_value from a correction point.

    Entry fields (quantity, rate, amount) are IMMUTABLE.
    Only running balance fields are updated.

    This is needed after:
      - A backdated entry is inserted
      - A reversal is posted for a past entry
    """
    q = StockLedger.query.filter_by(
        item_id=item_id,
        project_code=project_code,
        location_id=location_id,
    ).order_by(
        StockLedger.transaction_date.asc(),
        StockLedger.id.asc(),
    )

    if from_date:
        before_entry = StockLedger.query.filter_by(
            item_id=item_id,
            project_code=project_code,
            location_id=location_id,
        ).filter(
            StockLedger.transaction_date < from_date,
        ).order_by(
            StockLedger.transaction_date.desc(),
            StockLedger.id.desc(),
        ).first()

        running_qty = _d(before_entry.running_qty) if before_entry else Decimal("0")
        running_value = _d(before_entry.running_value) if before_entry else Decimal("0")

        q = q.filter(StockLedger.transaction_date >= from_date)
    else:
        running_qty = Decimal("0")
        running_value = Decimal("0")

    for entry in q.all():
        running_qty += _d(entry.quantity)
        running_value += _d(entry.amount)
        entry.running_qty = running_qty
        entry.running_value = running_value


# ─────────────────────────────────────────────────────────────────
# C8: GIN Rate Lookup (connects to WAC)
# ─────────────────────────────────────────────────────────────────

def stock_ledger_key(order_item_id, item_id):
    """
    The item_id a stock position is kept under in stock_ledger: always the
    ITEM MASTER id (items.id). One item has one stock position per project
    and location, whichever PO it came from, so its running balance and
    weighted average cost cover every receipt of that item.

    A PO line resolves to its order item's master item; a stock-based line
    already carries the master item_id.
    """
    if order_item_id:
        oi = OrderItem.query.get(order_item_id)
        if oi is not None:
            mid = master_item_id(oi)
            if mid:
                return mid
    return item_id


def master_item_id(order_item=None, item_code=None):
    """items.id of an order item (its `item` relation, else by item code)."""
    from app.models.item import Item
    if order_item is not None:
        if getattr(order_item, "item", None) is not None:
            return order_item.item.id
        item_code = item_code or order_item.item_code
    if item_code:
        it = Item.query.filter_by(item_code=item_code).first()
        return it.id if it else None
    return None


def stock_ledger_item_code(key, project_code):
    """item_code recorded on the stock position `key` (None if no entry)."""
    row = (StockLedger.query
           .filter_by(item_id=key, project_code=project_code)
           .filter(StockLedger.item_code.isnot(None))
           .order_by(StockLedger.id.desc())
           .first())
    return row.item_code if row else None


def get_gin_item_rate(item_id, project_code, location_id, as_of=None):
    """
    Return the rate to use for a GIN (stock-out) line.
    This is the WAC rate: running_value / running_qty.

    Falls back to Decimal("0") when no stock exists at that location.
    The caller should raise an error if zero-rate stock-outs are not allowed.
    """
    return get_wac(item_id, project_code, location_id, as_of=as_of)


def get_stock_balance(item_id, project_code, location_id):
    """
    Return (running_qty, running_value, wac_rate) for a stock position.
    Useful for reports and validation before issuing stock.
    """
    latest = _latest_running(item_id, project_code, location_id)
    if not latest:
        return Decimal("0"), Decimal("0"), Decimal("0")
    rq = _d(latest.running_qty)
    rv = _d(latest.running_value)
    wac = (rv / rq).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if rq > 0 else Decimal("0")
    return rq, rv, wac

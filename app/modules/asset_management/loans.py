"""Inter-project loans (ASSET_MANAGEMENT_PLAN.md §4.2): issue, receipt, dispute.

  issue_loan()       Inter_Project_Loan GIN final-approved → loan + lines,
                     lender AVAILABLE → owner lender / holder borrower IN_TRANSIT
  confirm_receipt()  receiving project confirms what arrived (LOAN_IN for a
                     loan, RETURN_IN for an approved Loan Return); short
                     quantity on a loan is a dispute the lender resolves
  resolve_dispute()  lender: it did arrive / it is back with us / it is lost
  reverse_receipt()  undo a receipt while nothing moved on after it

Every ledger row of a loan carries loan_id → the Loan Ledger.

Loan line counters (all changed under the line's row lock, next to their
ledger rows):
  pending (in transit) = issued − received − cancelled − transit_lost   (incl. disputed)
  outstanding          = received − returned − lost
"""
from datetime import date, datetime
from decimal import Decimal

from app.extensions import db
from app.models.asset import Asset
from app.models.assetMgmt import (
    AssetBatch, AssetLedger, AssetLoan, AssetLoanLine, AssetLoanReturn, AssetLoanReturnLine,
    AssetPosition, AssetReceipt, AssetReceiptLine, AssetUnit, GinItemUnit,
)
from app.response import res

from .common import LOCK_LOAN_NO, LOCK_RECEIPT_NO, AssetError, d, f, iso, next_no, parse_date, parse_qty, ts
from .positions import Slot, move, reverse_rows, slot
from .registration import is_individual
from . import item_loans

LIVE = ("IN_TRANSIT", "OPEN", "PARTIALLY_RETURNED")
RETURNABLE = ("OPEN", "PARTIALLY_RETURNED")
IN_FLIGHT_RETURN = "workflow_status LIKE 'Pending%' OR workflow_status = 'Approved'"


def as_date(v):
    if v is None:
        return date.today()
    return v.date() if isinstance(v, datetime) else v


# ── counters ────────────────────────────────────────────────────────────────

def pending_transit(ll):
    return d(ll.qty_issued) - d(ll.qty_received) - d(ll.qty_cancelled) - d(ll.qty_transit_lost)


def undisputed_transit(ll):
    return pending_transit(ll) - d(ll.qty_disputed)


def outstanding(ll):
    return d(ll.qty_received) - d(ll.qty_returned) - d(ll.qty_lost)


def in_flight(loan_line_id, exclude_return_id=None):
    """Quantity on submitted / approved Loan Returns not yet confirmed by the lender."""
    q = (db.session.query(db.func.coalesce(db.func.sum(AssetLoanReturnLine.qty - AssetLoanReturnLine.qty_received), 0))
         .join(AssetLoanReturn, AssetLoanReturn.id == AssetLoanReturnLine.return_id)
         .filter(AssetLoanReturnLine.loan_line_id == loan_line_id)
         .filter(db.or_(AssetLoanReturn.workflow_status.like("Pending%"),
                        AssetLoanReturn.workflow_status == "Approved")))
    if exclude_return_id:
        q = q.filter(AssetLoanReturn.id != exclude_return_id)
    return d(q.scalar())


def returnable(ll, exclude_return_id=None):
    return outstanding(ll) - in_flight(ll.id, exclude_return_id)


def lock_line(line_id):
    ll = (AssetLoanLine.query.filter_by(id=line_id).populate_existing().with_for_update().first())
    if not ll:
        raise AssetError("Loan line not found", 404)
    return ll


def lock_loan(loan_id):
    loan = AssetLoan.query.filter_by(id=loan_id).populate_existing().with_for_update().first()
    if not loan:
        raise AssetError("Loan not found", 404)
    return loan


def refresh_status(loan):
    if loan.status == "CANCELLED":
        return loan.status
    lines = AssetLoanLine.query.filter_by(loan_id=loan.id).all()
    rec = sum((d(x.qty_received) for x in lines), Decimal(0))
    back = sum((d(x.qty_returned) + d(x.qty_lost) for x in lines), Decimal(0))
    pend = sum((pending_transit(x) for x in lines), Decimal(0))
    out = rec - back
    if rec == 0 and pend > 0:
        loan.status = "IN_TRANSIT"
    elif out == 0 and pend == 0:
        loan.status = "SETTLED"
    elif back > 0:
        loan.status = "PARTIALLY_RETURNED"
    else:
        loan.status = "OPEN"
    loan.updated_at = datetime.utcnow()
    return loan.status


def live_loan_of_gin(gin_id):
    return AssetLoan.query.filter(AssetLoan.gin_id == gin_id, AssetLoan.status != "CANCELLED").first()


# ── picking stock ───────────────────────────────────────────────────────────

def free_positions(asset_code, at, batch_id=None, order_item_id=None):
    """Positions of an Asset Code at slot `at` with quantity, oldest batch first."""
    q = (db.session.query(AssetPosition, AssetBatch)
         .join(AssetBatch, AssetBatch.id == AssetPosition.batch_id)
         .filter(AssetPosition.asset_code == asset_code, AssetPosition.owner_project_code == at.owner,
                 AssetPosition.holder_project_code == at.holder, AssetPosition.bucket == at.bucket,
                 AssetPosition.qty > 0, AssetBatch.is_reversed.is_(False)))
    if batch_id:
        q = q.filter(AssetBatch.id == batch_id)
    if order_item_id:
        q = q.filter(AssetBatch.order_item_id == order_item_id)
    return q.order_by(AssetBatch.receipt_date, AssetBatch.id).all()


def free_qty(asset_code, at, batch_id=None, order_item_id=None):
    return sum((d(p.qty) for p, _ in free_positions(asset_code, at, batch_id, order_item_id)), Decimal(0))


def check_units(asset, unit_ids, at, batch_id=None, order_item_id=None, require_tagged=True):
    """Units picked for a movement: active, of this code (and batch), sitting at `at`."""
    if len(set(unit_ids)) != len(unit_ids):
        raise AssetError("The same unit is picked twice")
    units = AssetUnit.query.filter(AssetUnit.id.in_(unit_ids)).all() if unit_ids else []
    if len(units) != len(unit_ids):
        raise AssetError("Some picked units were not found")
    for u in units:
        name = u.unit_tag or f"#{u.id}"
        if u.asset_code != asset.asset_code or not u.is_active:
            raise AssetError(f"Unit {name} is not an active unit of {asset.asset_code}")
        if require_tagged and not u.unit_tag:
            raise AssetError("Untagged units cannot be moved — tag them first")
        if batch_id and u.batch_id != int(batch_id):
            raise AssetError(f"Unit {name} is not in the chosen batch")
        if order_item_id and (u.batch is None or u.batch.order_item_id != int(order_item_id)):
            raise AssetError(f"Unit {name} was not received on this order item")
        if (u.owner_project_code, u.holder_project_code, u.bucket) != tuple(at):
            raise AssetError(f"Unit {name} is at {u.holder_project_code} / {u.bucket.lower().replace('_', ' ')}"
                             f"{' (borrowed)' if u.owner_project_code != u.holder_project_code else ''}, not free here")
    return units


def allocate(asset, at, qty, batch_id=None, unit_ids=None, order_item_id=None):
    """[(batch, qty, unit_ids)] covering `qty` from `at`: picked units grouped by
    batch, else the pinned batch, else oldest batches first (FIFO)."""
    qty = d(qty)
    if unit_ids:
        units = check_units(asset, list(unit_ids), at, batch_id, order_item_id)
        by_batch = {}
        for u in units:
            by_batch.setdefault(u.batch_id, []).append(u.id)
        return [(AssetBatch.query.get(b), Decimal(len(ids)), ids) for b, ids in sorted(by_batch.items())]
    if is_individual(asset):
        raise AssetError(f"{asset.asset_code} is tracked unit by unit — pick the units (tags)")
    out, left = [], qty
    for pos, batch in free_positions(asset.asset_code, at, batch_id, order_item_id):
        if left <= 0:
            break
        take = min(left, d(pos.qty))
        out.append((batch, take, None))
        left -= take
    if left > 0:
        have = qty - left
        raise AssetError(f"Only {have:g} of {asset.asset_code} free at {at.holder}"
                         f"{' in the chosen batch' if batch_id else ''}; {qty:g} needed", 409)
    return out


def gin_unit_ids(gin_item_id):
    return [r.unit_id for r in GinItemUnit.query.filter_by(gin_item_id=gin_item_id).order_by(GinItemUnit.unit_id)]


# ── issue (GIN final approval) ──────────────────────────────────────────────

def issue_loan(gin, lines, user_id=None):
    """Same transaction as the GIN approval. Idempotent: a live loan of this GIN is returned as is."""
    existing = live_loan_of_gin(gin.id)
    if existing:
        return existing
    lender, borrower = gin.project_code, gin.to_project_code
    if not borrower or borrower == lender:
        raise AssetError("Inter-project loan GIN needs a To Project other than its own project")
    loan = AssetLoan(
        loan_no=next_no(AssetLoan, "loan_no", "LN-", LOCK_LOAN_NO, width=5),
        gin_id=gin.id, lender_project_code=lender, borrower_project_code=borrower,
        issue_date=as_date(gin.gin_date), expected_return_date=gin.expected_return_date,
        status="IN_TRANSIT", created_by=user_id,
    )
    db.session.add(loan)
    db.session.flush()
    for gi in sorted(lines, key=lambda x: x.id):
        if not gi.is_asset:
            # item line: the GIN's own stock-out already left A's stock (post_gin_stock)
            from .item_loans import issue_rate
            db.session.add(AssetLoanLine(
                loan_id=loan.id, gin_item_id=gi.id, item_id=gi.item_id,
                item_code=gi.item.item_code if gi.item else None, stock_location=gi.stock_location,
                rate=issue_rate(gi), qty_issued=d(gi.issue_qty)))
            continue
        asset = Asset.query.filter_by(asset_code=gi.asset_code).first()
        if not asset:
            raise AssetError(f"Asset Code {gi.asset_code} not found")
        for batch, q, uids in allocate(asset, slot(lender), gi.issue_qty, gi.asset_batch_id, gin_unit_ids(gi.id)):
            move(batch, q, txn_type="LOAN_ISSUE", ref_type="GIN", ref_id=gin.id, ref_line_id=gi.id,
                 ref_no=f"GIN {gin.gin_no}", src=slot(lender), dst=Slot(lender, borrower, "IN_TRANSIT"),
                 unit_ids=uids, txn_date=loan.issue_date, user_id=user_id, approved_by=user_id,
                 loan_id=loan.id, units_expected=is_individual(asset),
                 remarks=f"Loan {loan.loan_no} to {borrower}")
            for uid_ in (uids or [None]):
                db.session.add(AssetLoanLine(
                    loan_id=loan.id, gin_item_id=gi.id, asset_code=asset.asset_code, batch_id=batch.id,
                    unit_id=uid_, qty_issued=Decimal(1) if uid_ else q))
    db.session.flush()
    return loan


def cancel_loan_of_gin(gin, user_id=None, remarks=None):
    """GIN sent back / cancelled: only while nothing was received (§4.7)."""
    loan = live_loan_of_gin(gin.id)
    if not loan:
        return None
    loan = lock_loan(loan.id)
    blocker = loan_cancel_blocker(loan)
    if blocker:
        raise AssetError(blocker, 409)
    rows = AssetLedger.query.filter_by(ref_type="GIN", ref_id=gin.id, loan_id=loan.id,
                                       is_reversal=False, is_reversed=False).all()
    reverse_rows(rows, user_id, remarks or f"GIN {gin.gin_no} undone — loan {loan.loan_no} cancelled")
    for ll in loan.lines:
        ll.qty_cancelled = d(ll.qty_issued)
    loan.status = "CANCELLED"
    loan.updated_at = datetime.utcnow()
    db.session.flush()
    return loan


def loan_cancel_blocker(loan):
    if loan.status == "CANCELLED":
        return None
    touched = any(d(x.qty_received) or d(x.qty_disputed) or d(x.qty_transit_lost) or d(x.qty_cancelled)
                  for x in loan.lines)
    if touched:
        return (f"Loan {loan.loan_no}: {loan.borrower_project_code} has already confirmed receipt — "
                f"use a Loan Return instead")
    return None


# ── receipts ────────────────────────────────────────────────────────────────

def _post_receipt(rc, user_id):
    """Journal of a receipt's item lines (cost through ITRC); asset lines post nothing."""
    if not any(AssetLoanLine.query.get(rl.loan_line_id).is_item for rl in rc.lines if rl.loan_line_id):
        return
    from app.modules.finance.accounting.posting_engine import PostingError
    db.session.flush()
    try:
        item_loans.post(item_loans.RECEIPT_SRC, rc.id, user_id)
    except PostingError as e:
        raise AssetError(f"Accounting: {e}", 409)


def _new_receipt(kind, project_code, receipt_date, user_id, remarks=None, **refs):
    r = AssetReceipt(receipt_no=next_no(AssetReceipt, "receipt_no", "ARC-", LOCK_RECEIPT_NO, width=5),
                     kind=kind, project_code=project_code, receipt_date=receipt_date or date.today(),
                     remarks=remarks, confirmed_by=user_id, **refs)
    db.session.add(r)
    db.session.flush()
    return r


def _qty0(v, field):
    if v in (None, "", 0, "0"):
        return Decimal(0)
    return parse_qty(v, field)


def confirm_receipt(data, user_id):
    kind = (data.get("kind") or "").upper()
    project = (data.get("projectCode") or "").strip()
    if not project:
        raise AssetError("projectCode required")
    rdate = parse_date(data.get("receiptDate"), "receiptDate") or date.today()
    lines = data.get("lines") or []
    if not lines:
        raise AssetError("Nothing to confirm")
    if kind == "LOAN_IN":
        return _confirm_loan_in(data, project, rdate, lines, user_id)
    if kind == "RETURN_IN":
        return _confirm_return_in(data, project, rdate, lines, user_id)
    raise AssetError("kind must be LOAN_IN or RETURN_IN")


def _confirm_loan_in(data, project, rdate, lines, user_id):
    loan = lock_loan(int(data.get("loanId") or 0))
    if loan.borrower_project_code != project:
        raise AssetError(f"Loan {loan.loan_no} is not addressed to {project}", 403)
    if loan.status == "CANCELLED":
        raise AssetError(f"Loan {loan.loan_no} was cancelled")
    rc = _new_receipt("LOAN_IN", project, rdate, user_id, data.get("remarks"), gin_id=loan.gin_id, loan_id=loan.id)
    lender, borrower = loan.lender_project_code, loan.borrower_project_code
    done = 0
    for row in sorted(lines, key=lambda r: int(r.get("lineId") or 0)):
        ll = lock_line(int(row.get("lineId") or 0))
        if ll.loan_id != loan.id:
            raise AssetError("Line does not belong to this loan")
        got, short = _qty0(row.get("qtyReceived"), "qtyReceived"), _qty0(row.get("qtyShort"), "qtyShort")
        if got + short <= 0:
            continue
        open_ = undisputed_transit(ll)
        if got + short > open_:
            raise AssetError(f"{ll.asset_code}: only {open_:g} still to confirm on this line")
        if ll.unit_id and (got + short) != 1:
            raise AssetError("A tagged unit is received or short as a whole")
        if short and not (row.get("remark") or "").strip():
            raise AssetError("Say what is short (remark) — the lender has to resolve it")
        rl = AssetReceiptLine(receipt_id=rc.id, loan_line_id=ll.id, qty_received=got, qty_short=short,
                              unit_ids=[ll.unit_id] if ll.unit_id else None, remark=row.get("remark"),
                              stock_location=(row.get("stockLocation") or None) if ll.is_item else None)
        db.session.add(rl)
        db.session.flush()
        if ll.is_item:
            if got:
                item_loans.stock_move(item_loans.RECEIPT_SRC, rc.id, rl.id, rdate, ll, borrower,
                                      rl.stock_location, got, user_id)
                ll.qty_received = d(ll.qty_received) + got
            ll.qty_disputed = d(ll.qty_disputed) + short
            done += 1
            continue
        units = [ll.unit_id] if ll.unit_id else None
        transit = Slot(lender, borrower, "IN_TRANSIT")
        if got:
            move(ll.batch, got, txn_type="LOAN_RECEIPT", ref_type="ASSET_RECEIPT", ref_id=rc.id, ref_line_id=rl.id,
                 ref_no=rc.receipt_no, src=transit, dst=Slot(lender, borrower, "AVAILABLE"), unit_ids=units,
                 txn_date=rdate, user_id=user_id, loan_id=loan.id, remarks=rl.remark)
            ll.qty_received = d(ll.qty_received) + got
        if short:
            move(ll.batch, short, txn_type="LOAN_DISPUTE", ref_type="ASSET_RECEIPT", ref_id=rc.id,
                 ref_line_id=rl.id, ref_no=rc.receipt_no, src=transit, dst=transit, unit_ids=units,
                 txn_date=rdate, user_id=user_id, loan_id=loan.id, remarks=rl.remark)
            ll.qty_disputed = d(ll.qty_disputed) + short
        done += 1
    if not done:
        raise AssetError("Enter a received or short quantity on at least one line")
    _post_receipt(rc, user_id)
    refresh_status(loan)
    db.session.commit()
    return res("Receipt confirmed", {"id": rc.id, "receiptNo": rc.receipt_no, "loanStatus": loan.status}, 200)


def _confirm_return_in(data, project, rdate, lines, user_id):
    ret = (AssetLoanReturn.query.filter_by(id=int(data.get("returnId") or 0))
           .populate_existing().with_for_update().first())
    if not ret:
        raise AssetError("Loan return not found", 404)
    if ret.lender_project_code != project:
        raise AssetError(f"Return {ret.return_no} is not addressed to {project}", 403)
    if ret.workflow_status != "Approved":
        raise AssetError(f"Return {ret.return_no} is not approved yet")
    loan = lock_loan(ret.loan_id)
    rc = _new_receipt("RETURN_IN", project, rdate, user_id, data.get("remarks"), return_id=ret.id, loan_id=loan.id)
    lender = loan.lender_project_code
    done = 0
    for row in sorted(lines, key=lambda r: int(r.get("lineId") or 0)):
        line = (AssetLoanReturnLine.query.filter_by(id=int(row.get("lineId") or 0))
                .populate_existing().with_for_update().first())
        if not line or line.return_id != ret.id:
            raise AssetError("Line does not belong to this return")
        got = _qty0(row.get("qtyReceived"), "qtyReceived")
        if got <= 0:
            continue
        open_ = d(line.qty) - d(line.qty_received)
        if got > open_:
            raise AssetError(f"Only {open_:g} still to confirm on this line")
        ll = lock_line(line.loan_line_id)
        rl = AssetReceiptLine(receipt_id=rc.id, return_line_id=line.id, loan_line_id=ll.id, qty_received=got,
                              unit_ids=[line.unit_id] if line.unit_id else None, remark=row.get("remark"),
                              stock_location=(row.get("stockLocation") or ll.stock_location) if ll.is_item else None)
        db.session.add(rl)
        db.session.flush()
        if ll.is_item:
            item_loans.stock_move(item_loans.RECEIPT_SRC, rc.id, rl.id, rdate, ll, lender, rl.stock_location,
                                  got, user_id)
            line.qty_received = d(line.qty_received) + got
            ll.qty_returned = d(ll.qty_returned) + got
            done += 1
            continue
        move(line.batch, got, txn_type="RETURN_RECEIPT", ref_type="ASSET_RECEIPT", ref_id=rc.id, ref_line_id=rl.id,
             ref_no=rc.receipt_no, src=Slot(lender, lender, "IN_TRANSIT"),
             dst=Slot(lender, lender, "DAMAGED" if line.damaged else "AVAILABLE"),
             unit_ids=[line.unit_id] if line.unit_id else None, txn_date=rdate, user_id=user_id,
             loan_id=loan.id, require_tagged=False, remarks=rl.remark)
        line.qty_received = d(line.qty_received) + got
        ll.qty_returned = d(ll.qty_returned) + got
        done += 1
    if not done:
        raise AssetError("Enter a received quantity on at least one line")
    _post_receipt(rc, user_id)
    refresh_status(loan)
    db.session.commit()
    return res("Return received", {"id": rc.id, "receiptNo": rc.receipt_no, "loanStatus": loan.status}, 200)


RESOLVE_ACTIONS = {
    # action: (txn, destination(lender, borrower), counter moved to)
    "RECEIVED": ("LOAN_RECEIPT", lambda a, b: Slot(a, b, "AVAILABLE"), "qty_received"),
    "BACK_TO_STOCK": ("DISPUTE_BACK", lambda a, b: slot(a), "qty_cancelled"),
    "LOST": ("TRANSIT_LOST", lambda a, b: None, "qty_transit_lost"),
}


def resolve_dispute(loan_id, data, user_id):
    """Lender settles quantity the borrower reported short (§9)."""
    loan = lock_loan(loan_id)
    action = (data.get("action") or "").upper()
    if action not in RESOLVE_ACTIONS:
        raise AssetError("action must be RECEIVED, BACK_TO_STOCK or LOST")
    remark = (data.get("remark") or "").strip()
    if not remark:
        raise AssetError("Remark required")
    ll = lock_line(int(data.get("loanLineId") or 0))
    if ll.loan_id != loan.id:
        raise AssetError("Line does not belong to this loan")
    qty = parse_qty(data.get("qty"), "qty")
    if qty > d(ll.qty_disputed):
        raise AssetError(f"Only {d(ll.qty_disputed):g} is disputed on this line")
    txn, dst_of, counter = RESOLVE_ACTIONS[action]
    a, b = loan.lender_project_code, loan.borrower_project_code
    rc = _new_receipt("DISPUTE", a, date.today(), user_id, remark, gin_id=loan.gin_id, loan_id=loan.id)
    rl = AssetReceiptLine(receipt_id=rc.id, loan_line_id=ll.id, qty_received=qty,
                          unit_ids=[ll.unit_id] if ll.unit_id else None, remark=f"{action}: {remark}")
    db.session.add(rl)
    db.session.flush()
    if ll.is_item:
        # RECEIVED → into B's stock; BACK_TO_STOCK → back into A's; LOST → no stock (cost stays with A)
        if action == "RECEIVED":
            rl.stock_location = data.get("stockLocation") or None
            item_loans.stock_move(item_loans.RECEIPT_SRC, rc.id, rl.id, rc.receipt_date, ll, b,
                                  rl.stock_location, qty, user_id)
        elif action == "BACK_TO_STOCK":
            rl.stock_location = ll.stock_location
            item_loans.stock_move(item_loans.RECEIPT_SRC, rc.id, rl.id, rc.receipt_date, ll, a,
                                  rl.stock_location, qty, user_id)
        ll.qty_disputed = d(ll.qty_disputed) - qty
        setattr(ll, counter, d(getattr(ll, counter)) + qty)
        _post_receipt(rc, user_id)
        refresh_status(loan)
        db.session.commit()
        return res("Dispute resolved", {"loanStatus": loan.status, "receiptNo": rc.receipt_no}, 200)
    move(ll.batch, qty, txn_type=txn, ref_type="ASSET_RECEIPT", ref_id=rc.id, ref_line_id=rl.id,
         ref_no=rc.receipt_no, src=Slot(a, b, "IN_TRANSIT"), dst=dst_of(a, b),
         unit_ids=[ll.unit_id] if ll.unit_id else None, user_id=user_id, approved_by=user_id,
         loan_id=loan.id, remarks=remark)
    ll.qty_disputed = d(ll.qty_disputed) - qty
    setattr(ll, counter, d(getattr(ll, counter)) + qty)
    refresh_status(loan)
    db.session.commit()
    return res("Dispute resolved", {"loanStatus": loan.status, "receiptNo": rc.receipt_no}, 200)


def reverse_receipt(receipt_id, data, user_id):
    """Undo a receipt / dispute resolution while nothing moved on after it."""
    remark = (data.get("remark") or "").strip()
    if not remark:
        raise AssetError("Remark required")
    rc = AssetReceipt.query.filter_by(id=receipt_id).populate_existing().with_for_update().first()
    if not rc:
        raise AssetError("Receipt not found", 404)
    if rc.is_reversed:
        raise AssetError("Already reversed")
    if (data.get("projectCode") or rc.project_code) != rc.project_code:
        raise AssetError("Receipt belongs to another project", 403)
    loan = lock_loan(rc.loan_id)
    rows = AssetLedger.query.filter_by(ref_type="ASSET_RECEIPT", ref_id=rc.id,
                                       is_reversal=False, is_reversed=False).all()
    reverse_rows(rows, user_id, remark)
    # item lines: the stock that came in must still be there; then undo stock + journal
    item_lines = [(rl, AssetLoanLine.query.get(rl.loan_line_id)) for rl in rc.lines if rl.loan_line_id]
    item_lines = [(rl, ll) for rl, ll in item_lines if ll.is_item]
    if item_lines:
        checks = []
        for rl, ll in item_lines:
            action = (rl.remark or "").split(":", 1)[0] if rc.kind == "DISPUTE" else None
            if rc.kind == "LOAN_IN" or action == "RECEIVED":
                where = loan.borrower_project_code          # it went into B's stock
            elif rc.kind == "RETURN_IN" or action == "BACK_TO_STOCK":
                where = loan.lender_project_code            # it went into A's stock
            else:
                continue                                    # LOST: no stock moved
            checks.append((ll, where, rl.stock_location, d(rl.qty_received)))
        item_loans.reverse_stock(item_loans.RECEIPT_SRC, rc.id, checks, user_id)
        item_loans.reverse_post(item_loans.RECEIPT_SRC, rc.id, user_id, remark)
    for rl in rc.lines:
        ll = lock_line(rl.loan_line_id) if rl.loan_line_id else None
        if rc.kind == "LOAN_IN":
            ll.qty_received = d(ll.qty_received) - d(rl.qty_received)
            ll.qty_disputed = d(ll.qty_disputed) - d(rl.qty_short)
            if outstanding(ll) < in_flight(ll.id):
                raise AssetError("A Loan Return is already raised for these assets — reject it first", 409)
        elif rc.kind == "RETURN_IN":
            line = AssetLoanReturnLine.query.get(rl.return_line_id)
            line.qty_received = d(line.qty_received) - d(rl.qty_received)
            ll.qty_returned = d(ll.qty_returned) - d(rl.qty_received)
        elif rc.kind == "DISPUTE":
            action = (rl.remark or "").split(":", 1)[0]
            _, _, counter = RESOLVE_ACTIONS[action]
            setattr(ll, counter, d(getattr(ll, counter)) - d(rl.qty_received))
            ll.qty_disputed = d(ll.qty_disputed) + d(rl.qty_received)
    rc.is_reversed = True
    refresh_status(loan)
    db.session.commit()
    return res("Receipt reversed", {"loanStatus": loan.status}, 200)


# ── pending inbox ───────────────────────────────────────────────────────────

def _line_label(ll_or_line):
    ll = getattr(ll_or_line, "loan_line", None) or ll_or_line
    if getattr(ll, "is_item", False):
        it = ll.item
        return {"assetCode": None, "assetName": None, "batchId": None, "batchNo": None, "unitId": None,
                "unitTag": None, "serialNo": None, "isItem": True, "itemId": ll.item_id,
                "itemCode": ll.item_code, "itemName": it.item_name if it else None,
                "unit": it.unit.unit_name if it and it.unit else None,
                "stockLocation": ll.stock_location}
    b, u = ll_or_line.batch, ll_or_line.unit
    asset = Asset.query.filter_by(asset_code=b.asset_code).first() if b else None
    return {
        "assetCode": b.asset_code if b else None, "assetName": asset.asset_name if asset else None,
        "batchId": b.id if b else None, "batchNo": b.batch_no if b else None,
        "unitId": u.id if u else None, "unitTag": u.unit_tag if u else None,
        "serialNo": u.serial_no if u else None,
    }


def pending_receipts(args):
    project = args.get("projectCode")
    if not project:
        raise AssetError("projectCode required")
    return res("Pending receipts", pending_receipt_items(project), 200)


def pending_receipt_items(project):
    """Loans coming in and approved returns coming back that `project` has to confirm."""
    out = []
    loans = (AssetLoan.query.filter(AssetLoan.borrower_project_code == project, AssetLoan.status.in_(LIVE))
             .order_by(AssetLoan.id).all())
    for loan in loans:
        lines = [ll for ll in loan.lines if undisputed_transit(ll) > 0]
        if not lines:
            continue
        out.append({
            "kind": "LOAN_IN", "loanId": loan.id, "loanNo": loan.loan_no, "docId": loan.gin_id,
            "docNo": f"GIN {loan.gin.gin_no}" if loan.gin else None, "fromProject": loan.lender_project_code,
            "date": iso(loan.issue_date), "expectedReturnDate": iso(loan.expected_return_date),
            "lines": [{"lineId": ll.id, **_line_label(ll), "qtyPending": f(undisputed_transit(ll)),
                       **({"locations": item_loans.locations(ll.item_id, project)} if ll.is_item else {})}
                      for ll in lines],
        })
    rets = (AssetLoanReturn.query.filter(AssetLoanReturn.lender_project_code == project,
                                         AssetLoanReturn.workflow_status == "Approved")
            .order_by(AssetLoanReturn.id).all())
    for ret in rets:
        lines = [x for x in ret.lines if d(x.qty) > d(x.qty_received)]
        if not lines:
            continue
        out.append({
            "kind": "RETURN_IN", "returnId": ret.id, "loanId": ret.loan_id, "loanNo": ret.loan.loan_no,
            "docId": ret.id, "docNo": ret.return_no, "docUuid": ret.return_uuid,
            "fromProject": ret.borrower_project_code, "date": iso(ret.return_date),
            "lines": [{"lineId": x.id, **_line_label(x), "mode": x.mode, "damaged": bool(x.damaged),
                       "qtyPending": f(d(x.qty) - d(x.qty_received))} for x in lines],
        })
    return out


def receipt_out(rc):
    return {
        "id": rc.id, "receiptNo": rc.receipt_no, "kind": rc.kind, "projectCode": rc.project_code,
        "receiptDate": iso(rc.receipt_date), "remarks": rc.remarks, "isReversed": bool(rc.is_reversed),
        "confirmedBy": rc.confirmer.username if rc.confirmer else None, "createdAt": ts(rc.created_at),
        "lines": [{"id": x.id, "loanLineId": x.loan_line_id, "returnLineId": x.return_line_id,
                   "qtyReceived": f(x.qty_received), "qtyShort": f(x.qty_short), "remark": x.remark,
                   "stockLocation": x.stock_location}
                  for x in rc.lines],
    }

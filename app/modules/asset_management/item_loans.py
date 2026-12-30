"""Item loans on the inter-project loan GIN (ASSET_MANAGEMENT_PLAN.md "Item loans on the loan GIN").

An Item master line on an Inter_Project_Loan GIN lends material from the
lender's stock. Quantity lives in stock_ledger, the cost moves through ITRC
(Inter-project Transfer Clearing), exactly like a site transfer:

  GIN approval (lender A)      stock −qty at A (the GIN's own post_gin_stock)
                               Dr ITRC / Cr item CC  (project A)      ← source "gin"
  borrower confirms (B)        stock +qty at B                        ← "asset_receipt"
                               Dr item CC / Cr ITRC  (project B)
  Loan Return approved (B)     stock −qty at B                        ← "asset_loan_return"
                               Dr ITRC / Cr item CC  (project B)
  lender confirms return (A)   stock +qty at A                        ← "asset_receipt"
                               Dr item CC / Cr ITRC  (project A)
  short qty: back to stock     stock +qty at A; Dr item CC / Cr ITRC (A)
             lost in transit   no stock;        Dr item CC / Cr ITRC (A) — a cost of A

Every value uses the loan line's rate (the lender's stock rate at issue), so
ITRC nets to zero once a loan is settled. Repayment is in kind: the same item,
any lot, in parts.
"""
from decimal import ROUND_HALF_UP, Decimal

from .common import AssetError, d

GIN_SRC, RECEIPT_SRC, RETURN_SRC = "gin", "asset_receipt", "asset_loan_return"
TWO = Decimal("0.01")


def value(qty, rate):
    return (d(qty) * d(rate)).quantize(TWO, rounding=ROUND_HALF_UP)


# ── stock ───────────────────────────────────────────────────────────────────

def balance(item_id, project, location):
    from app.modules.finance.accounting.stock_ledger_service import get_stock_balance
    return get_stock_balance(item_id, project, location or None)[0]


def locations(item_id, project):
    """Locations of `project` holding this item, with quantity: [{location, qty}]
    (location None = stock kept without a location)."""
    from sqlalchemy import func
    from app.extensions import db
    from app.models.stockLedger import StockLedger
    rows = (db.session.query(StockLedger.location_id, func.sum(StockLedger.quantity))
            .filter(StockLedger.item_id == item_id, StockLedger.project_code == project)
            .group_by(StockLedger.location_id).having(func.sum(StockLedger.quantity) > 0).all())
    return [{"location": loc, "qty": float(q)} for loc, q in rows]


def issue_rate(gi):
    """The lender's stock-out rate of a GIN line (posted just before the loan is created)."""
    from app.models.stockLedger import StockLedger
    sl = StockLedger.query.filter_by(source_type=GIN_SRC, source_id=gi.gin_id, source_line_id=gi.id,
                                     is_reversal=False).first()
    if sl is not None and d(sl.quantity):
        return (abs(d(sl.amount)) / abs(d(sl.quantity))).quantize(Decimal("0.0001"))
    return d(gi.rate)


def stock_move(source_type, source_id, line_id, when, ll, project, location, qty, user_id):
    """One stock_ledger row for an item loan line (+ in, − out) at the loan rate."""
    from app.modules.finance.accounting.stock_ledger_service import post_stock_entry
    return post_stock_entry(
        source_type=source_type, source_id=source_id, source_line_id=line_id, transaction_date=when,
        item_id=ll.item_id, item_code=ll.item_code, project_code=project, location_id=location or None,
        quantity=qty, rate=d(ll.rate), user_id=user_id,
        item_description=ll.item.item_name if ll.item else None,
    )


def need_stock(ll, project, location, qty, what):
    have = balance(ll.item_id, project, location)
    if d(qty) > have:
        raise AssetError(f"{ll.item_code}: only {have:g} in stock at {project}"
                         f"{f' / {location}' if location else ''} — {what} needs {d(qty):g}", 409)


def reverse_stock(source_type, source_id, checks, user_id):
    """Undo stock rows of a document. checks = [(ll, project, location, qty_in)]:
    a reversed stock-in must still be in stock (not consumed since)."""
    from app.modules.finance.accounting.stock_ledger_service import StockLedgerError, reverse_stock_entry
    for ll, project, location, qty in checks:
        if qty > 0:
            need_stock(ll, project, location, qty, "this reversal")
    try:
        reverse_stock_entry(source_type, source_id, user_id=user_id)
    except StockLedgerError as e:
        raise AssetError(str(e), 409)


def reverse_post(source_type, source_id, user_id, remark):
    from app.modules.finance.accounting.posting_engine import reverse_posting
    reverse_posting(source_type, source_id, user_id=user_id, remarks=remark)


def post(source_type, source_id, user_id):
    from app.modules.finance.accounting.posting_engine import post_document
    post_document(source_type, source_id, user_id=user_id)


# ── journal lines (posting rules) ───────────────────────────────────────────

def _cc_of(item_codes):
    from app.modules.finance.accounting.stock_posting_rules import _build_item_cc_map
    return _build_item_cc_map(set(item_codes))


def _itrc():
    from app.modules.finance.accounting.stock_posting_rules import ITRC_CC_CODE, _cc
    cc_id, code = _cc(ITRC_CC_CODE)
    if cc_id is None:
        from app.modules.finance.accounting.posting_engine import PostingError
        raise PostingError(f"Inter-project transfer clearing CC '{ITRC_CC_CODE}' not found in cc_codes")
    return cc_id, code


def _pair(rows, project, item_side, narration_head):
    """rows = [(ll, amount, source_line_id, narration)]; item_side 'Dr' (cost in) or 'Cr' (cost out)."""
    from app.modules.finance.accounting.stock_posting_rules import _item_cc, _line
    rows = [r for r in rows if r[1] > 0]
    if not rows:
        return []
    cc_map = _cc_of(r[0].item_code for r in rows)
    lines, total = [], Decimal(0)
    for ll, amt, line_id, narr in rows:
        cc_id, cc_code = _item_cc(ll.item_code, cc_map)
        lines.append(_line(cc_id, cc_code, item_side, amt, project, narr, line_id))
        total += amt
    itrc_id, itrc_code = _itrc()
    lines.append(_line(itrc_id, itrc_code, "Cr" if item_side == "Dr" else "Dr", total, project, narration_head))
    return lines


def gin_loan_out(gin):
    """Lender side at GIN approval: Dr ITRC / Cr item CC for the item lines."""
    from app.modules.finance.accounting.stock_posting_rules import _header
    from app.models.assetMgmt import AssetLoan
    rows = []
    for gi in gin.items:
        if gi.is_asset or not gi.item_id or d(gi.issue_qty) <= 0:
            continue
        code = gi.item.item_code if gi.item else None
        ll = _Line(gi.item_id, code)
        rows.append((ll, value(gi.issue_qty, issue_rate(gi)), gi.id,
                     f"Lent to {gin.to_project_code}: {code or ''} qty={d(gi.issue_qty):g}"))
    loan = AssetLoan.query.filter(AssetLoan.gin_id == gin.id, AssetLoan.status != "CANCELLED").first()
    head = f"Inter-project loan out (in transit): GIN {gin.gin_no}" + (f" / {loan.loan_no}" if loan else "")
    lines = _pair(rows, gin.project_code, "Cr", head)
    return (_header(gin.gin_date, gin.gin_no, gin.project_code), lines) if lines else (None, [])


class _Line:
    """Minimal stand-in carrying what _pair reads from a loan line."""
    def __init__(self, item_id, item_code):
        self.item_id, self.item_code = item_id, item_code


def receipt_lines(receipt_id):
    """asset_receipt posting rule — item lines only (asset lines have no GL)."""
    from app.models.assetMgmt import AssetLoan, AssetLoanLine, AssetLoanReturnLine, AssetReceipt
    from app.modules.finance.accounting.stock_posting_rules import _header
    rc = AssetReceipt.query.get(receipt_id)
    if not rc:
        return None, []
    loan = AssetLoan.query.get(rc.loan_id)
    a, b = loan.lender_project_code, loan.borrower_project_code
    by_project = {}
    for rl in rc.lines:
        ll = AssetLoanLine.query.get(rl.loan_line_id) if rl.loan_line_id else None
        if not ll or not ll.is_item or d(rl.qty_received) <= 0:
            continue
        amt = value(rl.qty_received, ll.rate)
        q = f"{d(rl.qty_received):g}"
        if rc.kind == "LOAN_IN":
            project, narr = b, f"Borrowed from {a} ({loan.loan_no}): {ll.item_code} qty={q}"
        elif rc.kind == "RETURN_IN":
            ret_line = AssetLoanReturnLine.query.get(rl.return_line_id)
            project, narr = a, f"Returned by {b} ({loan.loan_no}{', ' + ret_line.ret.return_no if ret_line else ''}): " \
                               f"{ll.item_code} qty={q}"
        else:   # DISPUTE — action in the remark prefix
            action = (rl.remark or "").split(":", 1)[0]
            if action == "RECEIVED":
                project, narr = b, f"Borrowed from {a} ({loan.loan_no}, after dispute): {ll.item_code} qty={q}"
            elif action == "BACK_TO_STOCK":
                project, narr = a, f"Short on loan {loan.loan_no}, back in stock: {ll.item_code} qty={q}"
            else:
                project, narr = a, f"Lost in transit on loan {loan.loan_no}: {ll.item_code} qty={q}"
        by_project.setdefault(project, []).append((ll, amt, rl.id, narr))
    if not by_project:
        return None, []
    lines = []
    for project, rows in by_project.items():
        lines += _pair(rows, project, "Dr", f"Inter-project loan {loan.loan_no}: {rc.receipt_no}")
    return _header(rc.receipt_date, rc.receipt_no, rc.project_code), lines


def return_lines(return_id):
    """asset_loan_return posting rule — borrower sends items back: Dr ITRC / Cr item CC (B)."""
    from app.models.assetMgmt import AssetLoanReturn
    from app.modules.finance.accounting.stock_posting_rules import _header
    ret = AssetLoanReturn.query.get(return_id)
    if not ret:
        return None, []
    rows = [(x.loan_line, value(x.qty, x.loan_line.rate), x.id,
             f"Returned to {ret.lender_project_code} ({ret.loan.loan_no}): {x.loan_line.item_code} qty={d(x.qty):g}")
            for x in ret.lines if x.mode == "ITEM"]
    lines = _pair(rows, ret.borrower_project_code, "Cr", f"Loan return {ret.return_no} (in transit)")
    return (_header(ret.return_date, ret.return_no, ret.borrower_project_code), lines) if lines else (None, [])


def has_items(lines):
    return any(getattr(x, "is_item", False) or getattr(x, "mode", None) == "ITEM" for x in lines)

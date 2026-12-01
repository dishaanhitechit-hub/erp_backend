"""
Fund Head ledger — the ONLY code that writes fund_head_entries.

Every document that moves fund-head money says what it SHOULD hold right now
(`wants_for`), and `sync` makes the entries match:

  Sale Receipt          POSTED IN  (receipt amount → its head)
  Bill Payment (BPR)    Draft / Pending / Reback  → RESERVED OUT
                        Approved                  → POSTED OUT
                        Rejected / Cancelled / deleted → nothing
  Fund Head Transfer    Draft / Pending / Reback  → RESERVED OUT of from-head
                        Approved                  → POSTED OUT of from-head + POSTED IN to to-head
                        Rejected / Cancelled / deleted → nothing

Changing what a document wants:
  * a RESERVED entry that is no longer wanted is RELEASED;
  * a RESERVED entry becomes POSTED on final approval;
  * a POSTED entry is never edited or deleted — it is flagged is_reversed and
    an opposite POSTED entry is added (same rule as the accounting ledger).

`sync` runs automatically from a SQLAlchemy session hook (register_listeners),
so every path — create, edit, submit, approve, reback, reject, cancel, reback
after approval, delete manager — keeps the heads right without each service
remembering to call it. Services call `problem_for` first to give the user a
clean 400 instead of a failed commit.

Rule that blocks: a change may not leave a head with less than zero available
money (posted − reserved), unless the head was already that low and the change
does not make it worse.
"""
from collections import namedtuple
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from flask import current_app, has_app_context
from sqlalchemy import case, event, func

from app.extensions import db
from app.models.fundHead import FundHead, FundHeadAdjustment, FundHeadAllocation, FundHeadEntry, FundHeadTransfer

ACTIVE_STATES = ("RESERVED", "POSTED")
OPEN_STATUSES_PREFIX = ("Draft", "Pending", "Reback")
TWO = Decimal("0.01")

Want = namedtuple("Want", "head_id bank_cash_id direction amount state entry_date project_code source_no")


class FundHeadError(Exception):
    """A fund-head rule was broken; the message is for the user."""


def money(v):
    return Decimal(str(v or 0)).quantize(TWO, rounding=ROUND_HALF_UP)


def fmt_inr(v):
    return f"₹{money(v):,.2f}"


def fund_head_required():
    """When True, receipts and bill payments must pick a fund head."""
    if not has_app_context():
        return False
    return bool(current_app.config.get("FUND_HEAD_REQUIRED"))


# ══════════════════════════════════════════════════════════════════
# WHAT EACH DOCUMENT WANTS
# ══════════════════════════════════════════════════════════════════

def _is_open(status):
    status = status or "Draft"
    return any(status.startswith(p) for p in OPEN_STATUSES_PREFIX)


def _receipt_bank(obj):
    if obj.payment_mode == "Bank":
        return obj.bank_ac_id
    if obj.payment_mode == "Cash":
        return obj.cash_ac_id
    return obj.bank_ac_id or obj.cash_ac_id


def source_type_of(obj):
    from app.models.saleReceipt import SaleReceiptMaster
    from app.models.billPaymentReceipt import BillPaymentReceiptMaster
    if isinstance(obj, SaleReceiptMaster):
        return "sale_receipt"
    if isinstance(obj, BillPaymentReceiptMaster):
        return "bill_payment"
    if isinstance(obj, FundHeadTransfer):
        return "fund_head_transfer"
    if isinstance(obj, FundHeadAdjustment):
        return "fund_head_adjustment"
    return None


def doc_amount(obj):
    st = source_type_of(obj)
    return money(obj.total_amount if st == "sale_receipt" else obj.total_invoice_amount)


def doc_parts(obj):
    """[(head_id, amount)] of a receipt / payment: its split rows, else its one head for the whole amount."""
    splits = [a for a in (getattr(obj, "fund_splits", None) or []) if a.head_id]
    if splits:
        return [(a.head_id, money(a.amount)) for a in splits]
    if obj.fund_head_id:
        return [(obj.fund_head_id, doc_amount(obj))]
    return []


def wants_for(obj, deleted=False):
    st = source_type_of(obj)
    if deleted or st is None:
        return []

    if st == "sale_receipt":
        if doc_amount(obj) <= 0:
            return []
        return [Want(hid, _receipt_bank(obj), "IN", amt, "POSTED",
                     obj.entry_date or date.today(), obj.project_code, obj.receipt_no)
                for hid, amt in doc_parts(obj) if amt > 0]

    if st == "bill_payment":
        if doc_amount(obj) <= 0:
            return []
        status = obj.workflow_status or "Draft"
        if status == "Approved":
            state = "POSTED"
        elif _is_open(status):
            state = "RESERVED"
        else:
            return []
        return [Want(hid, _receipt_bank(obj), "OUT", amt, state,
                     obj.payment_date or date.today(), obj.project_code, obj.receipt_no)
                for hid, amt in doc_parts(obj) if amt > 0]

    if st == "fund_head_adjustment":
        amt = money(obj.amount)
        if amt <= 0 or (obj.status or "Active") != "Active":
            return []
        head = obj.head or db.session.get(FundHead, obj.head_id)
        return [Want(obj.head_id, head.bank_cash_id if head else None, obj.direction, amt, "POSTED",
                     obj.adjustment_date or date.today(), obj.project_code, obj.adjustment_no)]

    # fund_head_transfer
    amt = money(obj.amount)
    if amt <= 0 or ((obj.status or "Active") != "Active" and obj.workflow_status != "Approved"):
        return []
    status = obj.workflow_status or "Draft"
    from_head = obj.from_head or FundHead.query.get(obj.from_head_id)
    to_head = obj.to_head or FundHead.query.get(obj.to_head_id)
    d = obj.transfer_date or date.today()
    if status == "Approved":
        return [
            Want(obj.from_head_id, from_head.bank_cash_id if from_head else None, "OUT", amt, "POSTED",
                 d, obj.project_code, obj.transfer_no),
            Want(obj.to_head_id, to_head.bank_cash_id if to_head else None, "IN", amt, "POSTED",
                 d, obj.project_code, obj.transfer_no),
        ]
    if _is_open(status):
        return [Want(obj.from_head_id, from_head.bank_cash_id if from_head else None, "OUT", amt, "RESERVED",
                     d, obj.project_code, obj.transfer_no)]
    return []


# ══════════════════════════════════════════════════════════════════
# BALANCES
# ══════════════════════════════════════════════════════════════════

def _sums_query(head_ids=None, exclude=None, only=None):
    E = FundHeadEntry
    q = db.session.query(
        E.head_id,
        func.coalesce(func.sum(case(((E.state == "POSTED") & (E.direction == "IN"), E.amount), else_=0)), 0),
        func.coalesce(func.sum(case(((E.state == "POSTED") & (E.direction == "OUT"), E.amount), else_=0)), 0),
        func.coalesce(func.sum(case(((E.state == "RESERVED") & (E.direction == "OUT"), E.amount), else_=0)), 0),
    ).filter(E.state.in_(ACTIVE_STATES))
    if head_ids is not None:
        q = q.filter(E.head_id.in_(list(head_ids) or [-1]))
    if exclude:
        st, sid = exclude
        q = q.filter(~((E.source_type == st) & (E.source_id == sid)))
    if only:
        st, sid = only
        q = q.filter(E.source_type == st, E.source_id == sid)
    return q.group_by(E.head_id)


def head_balances(head_ids=None, exclude=None, only=None):
    """{head_id: {"in", "out", "posted", "reserved", "available"}} — own money only."""
    out = {}
    with db.session.no_autoflush:
        rows = _sums_query(head_ids, exclude, only).all()
    for hid, pin, pout, res in rows:
        pin, pout, res = money(pin), money(pout), money(res)
        out[hid] = {"in": pin, "out": pout, "posted": pin - pout, "reserved": res,
                    "available": pin - pout - res}
    if head_ids is not None:
        zero = Decimal("0.00")
        for hid in head_ids:
            out.setdefault(hid, {"in": zero, "out": zero, "posted": zero, "reserved": zero, "available": zero})
    return out


def _contrib(wants):
    c = {}
    for w in wants:
        sign = Decimal(1) if w.direction == "IN" else Decimal(-1)
        if w.direction == "IN" and w.state != "POSTED":
            continue  # a reserved IN adds nothing yet (not used today)
        c[w.head_id] = c.get(w.head_id, Decimal("0")) + sign * w.amount
    return c


# ══════════════════════════════════════════════════════════════════
# VALIDATION (no writes)
# ══════════════════════════════════════════════════════════════════

def _check_heads(obj, wants):
    st = source_type_of(obj)
    heads = {}
    for w in wants:
        h = db.session.get(FundHead, w.head_id)
        if not h:
            raise FundHeadError("Selected fund head does not exist")
        if (h.status or "Active") != "Active":
            raise FundHeadError(f"Fund head '{h.path()}' is inactive")
        heads[h.id] = h
        if st in ("sale_receipt", "bill_payment"):
            if not w.bank_cash_id:
                raise FundHeadError("Choose the bank / cash account before choosing a fund head")
            if not h.usable_from(w.bank_cash_id):
                raise FundHeadError(
                    f"Fund head '{h.path()}' belongs to another bank / cash account — "
                    "pick a head of this account or a shared head")
    return heads


def _check_balance(st, sid, wants, heads, lock=False):
    old = {}
    if sid is not None:
        for hid, b in head_balances(only=(st, sid)).items():
            old[hid] = b["available"]
    new = _contrib(wants)
    touched = sorted(set(old) | set(new))
    if not touched:
        return
    if lock:
        db.session.query(FundHead.id).filter(FundHead.id.in_(touched)).order_by(FundHead.id).with_for_update().all()
    others = head_balances(touched, exclude=(st, sid) if sid is not None else None)
    for hid in touched:
        o = others[hid]["available"]
        n = new.get(hid, Decimal("0"))
        before = o + old.get(hid, Decimal("0"))
        after = o + n
        if after < 0 and after < before:
            h = heads.get(hid) or FundHead.query.get(hid)
            name = h.path() if h else f"#{hid}"
            if n < 0:
                raise FundHeadError(
                    f"Fund head '{name}' has only {fmt_inr(o)} available — need {fmt_inr(-n)}. "
                    "Pick another head or take a loan from another head (Fund Head Transfer).")
            raise FundHeadError(
                f"Fund head '{name}': {fmt_inr(-after)} of this money is already spent or reserved — "
                "it cannot be reduced or removed.")


def problem_for(obj, require_head=None):
    """
    None when `obj` (a SaleReceiptMaster / BillPaymentReceiptMaster /
    FundHeadTransfer, saved or not) may hold what it wants, else the message.
    Call before commit for a clean 400.
    """
    st = source_type_of(obj)
    if st is None:
        return None
    if require_head is None:
        require_head = fund_head_required()
    try:
        if st in ("sale_receipt", "bill_payment"):
            noun = "receipt" if st == "sale_receipt" else "payment"
            if require_head and not doc_parts(obj) and doc_amount(obj) > 0:
                return "Choose a fund head for this " + noun
            splits = getattr(obj, "fund_splits", None) or []
            if splits:
                total = sum((money(a.amount) for a in splits), Decimal("0"))
                if total != doc_amount(obj):
                    return (f"The fund head split adds up to {fmt_inr(total)} but the {noun} is "
                            f"{fmt_inr(doc_amount(obj))} — make the parts add up to the {noun} amount")
        if st == "fund_head_transfer":
            p = _transfer_problem(obj)
            if p:
                return p
        with db.session.no_autoflush:
            wants = wants_for(obj)
            heads = _check_heads(obj, wants)
            _check_balance(st, obj.id, wants, heads)
    except FundHeadError as e:
        return str(e)
    return None


def loan_outstanding(lender_id, borrower_id, exclude_transfer_id=None):
    """What borrower still owes lender: approved LOANs lender→borrower minus approved REPAYMENTs borrower→lender."""
    T = FundHeadTransfer
    q = db.session.query(
        func.coalesce(func.sum(case(
            ((T.transfer_type == "LOAN") & (T.from_head_id == lender_id) & (T.to_head_id == borrower_id), T.amount),
            else_=0)), 0),
        func.coalesce(func.sum(case(
            ((T.transfer_type == "REPAYMENT") & (T.from_head_id == borrower_id) & (T.to_head_id == lender_id), T.amount),
            else_=0)), 0),
    ).filter(T.workflow_status == "Approved")
    if exclude_transfer_id:
        q = q.filter(T.id != exclude_transfer_id)
    with db.session.no_autoflush:
        lent, repaid = q.one()
    return money(lent) - money(repaid)


def _transfer_problem(t):
    if not t.from_head_id or not t.to_head_id:
        return "Choose both the 'from' head and the 'to' head"
    if int(t.from_head_id) == int(t.to_head_id):
        return "'From' and 'to' must be different heads"
    if money(t.amount) <= 0:
        return "Amount must be more than zero"
    if t.transfer_type not in ("LOAN", "REPAYMENT", "TRANSFER"):
        return "Type must be LOAN, REPAYMENT or TRANSFER"
    with db.session.no_autoflush:
        f, to = FundHead.query.get(t.from_head_id), FundHead.query.get(t.to_head_id)
    if not f or not to:
        return "Selected fund head does not exist"
    for h in (f, to):
        if (h.status or "Active") != "Active":
            return f"Fund head '{h.path()}' is inactive"
    fb, tb = f.bank_ids(), to.bank_ids()            # None = shared with every account
    if fb is not None and tb is not None and not (fb & tb):
        return ("These heads belong to different bank / cash accounts — "
                "move money between accounts with a Contra Entry first")
    if t.transfer_type == "REPAYMENT" and (t.workflow_status or "Draft") != "Approved":
        owed = loan_outstanding(lender_id=to.id, borrower_id=f.id, exclude_transfer_id=t.id)
        if money(t.amount) > owed:
            return (f"'{f.path()}' owes '{to.path()}' only {fmt_inr(owed)} — "
                    "a repayment cannot be more than what is owed")
    return None


# ══════════════════════════════════════════════════════════════════
# SYNC (writes)
# ══════════════════════════════════════════════════════════════════

def _key(x):
    return (x.head_id, x.bank_cash_id, x.direction, money(x.amount))


def sync(obj, deleted=False, source_id=None, user_id=None):
    """Make the entries of `obj` match what it wants. Raises FundHeadError."""
    st = source_type_of(obj)
    sid = source_id if source_id is not None else obj.id
    if st is None or sid is None:
        return
    with db.session.no_autoflush:
        wants = wants_for(obj, deleted=deleted)
        current = FundHeadEntry.query.filter(
            FundHeadEntry.source_type == st,
            FundHeadEntry.source_id == sid,
            FundHeadEntry.state.in_(ACTIVE_STATES),
            FundHeadEntry.is_reversed.is_(False),
            FundHeadEntry.reverses_entry_id.is_(None),
        ).order_by(FundHeadEntry.id).all()
        if not wants and not current:
            return

        heads = _check_heads(obj, wants) if wants else {}
        _check_balance(st, sid, wants, heads, lock=True)

        remaining = list(current)
        to_create = []
        for w in wants:
            match = next((c for c in remaining if _key(c) == _key(w) and c.state == w.state), None)
            if match is None and w.state == "POSTED":
                match = next((c for c in remaining if _key(c) == _key(w) and c.state == "RESERVED"), None)
                if match is not None:
                    match.state = "POSTED"
                    match.entry_date = w.entry_date
            if match is not None:
                remaining.remove(match)
                if match.source_no != w.source_no:
                    match.source_no = w.source_no
            else:
                to_create.append(w)

        for c in remaining:
            if c.state == "RESERVED":
                c.state = "RELEASED"
                c.remarks = ((c.remarks or "") + " | released").strip(" |")
            else:
                c.is_reversed = True
                db.session.add(FundHeadEntry(
                    head_id=c.head_id, bank_cash_id=c.bank_cash_id, entry_date=date.today(),
                    direction="OUT" if c.direction == "IN" else "IN", amount=c.amount, state="POSTED",
                    source_type=st, source_id=sid, source_no=c.source_no, project_code=c.project_code,
                    reverses_entry_id=c.id, remarks="Reversal (document changed, cancelled or deleted)",
                    created_by=user_id,
                ))

        for w in to_create:
            db.session.add(FundHeadEntry(
                head_id=w.head_id, bank_cash_id=w.bank_cash_id, entry_date=w.entry_date,
                direction=w.direction, amount=w.amount, state=w.state,
                source_type=st, source_id=sid, source_no=w.source_no, project_code=w.project_code,
                created_by=user_id,
            ))


# ══════════════════════════════════════════════════════════════════
# SESSION HOOK — keeps every path in step
# ══════════════════════════════════════════════════════════════════

_PENDING = "fund_head_pending"
_BUSY = "fund_head_busy"


def _tracked(obj):
    return source_type_of(obj) is not None


def _split_parent(session, obj):
    """The receipt / payment a FundHeadAllocation row belongs to (it may be loaded or not)."""
    if not isinstance(obj, FundHeadAllocation):
        return None
    if obj.receipt_id:
        from app.models.saleReceipt import SaleReceiptMaster
        return obj.receipt or session.get(SaleReceiptMaster, obj.receipt_id)
    if obj.payment_id:
        from app.models.billPaymentReceipt import BillPaymentReceiptMaster
        return obj.payment or session.get(BillPaymentReceiptMaster, obj.payment_id)
    return obj.receipt or obj.payment


def _after_flush(session, flush_context):
    if session.info.get(_BUSY):
        return
    pending = session.info.setdefault(_PENDING, {})
    deleted_ids = {(source_type_of(o), o.id) for o in session.deleted if _tracked(o) and o.id is not None}
    for obj in list(session.new) + list(session.dirty) + list(session.deleted):
        parent = _split_parent(session, obj)          # a split row changed → its document re-syncs
        if parent is not None and parent.id is not None:
            key = (source_type_of(parent), parent.id)
            if key not in deleted_ids:
                pending[key] = (parent, False)
    for obj in list(session.new) + list(session.dirty):
        if _tracked(obj) and obj.id is not None:
            pending[(source_type_of(obj), obj.id)] = (obj, False)
    for obj in list(session.deleted):
        if _tracked(obj) and obj.id is not None:
            pending[(source_type_of(obj), obj.id)] = (obj, True)


def _after_flush_postexec(session, flush_context):
    pending = session.info.pop(_PENDING, None)
    if not pending or session.info.get(_BUSY):
        return
    session.info[_BUSY] = True
    try:
        for (st, sid), (obj, deleted) in pending.items():
            uid = getattr(obj, "updated_by", None) or getattr(obj, "created_by", None)
            sync(obj, deleted=deleted, source_id=sid, user_id=uid)
    finally:
        session.info.pop(_BUSY, None)


def _after_rollback(session):
    session.info.pop(_PENDING, None)
    session.info.pop(_BUSY, None)


_registered = False


def register_listeners():
    global _registered
    if _registered:
        return
    from sqlalchemy.orm import Session
    event.listen(Session, "after_flush", _after_flush)
    event.listen(Session, "after_flush_postexec", _after_flush_postexec)
    event.listen(Session, "after_soft_rollback", lambda s, prev: _after_rollback(s))
    _registered = True


# ══════════════════════════════════════════════════════════════════
# SPLIT ACROSS HEADS (receipt / payment forms)
# ══════════════════════════════════════════════════════════════════

def apply_split(doc, data):
    """
    "fundHeadSplit": [{"headId", "amount"}, …] from the form (only when the key is sent):
      [] / one row  → a single head (fund_head_id), no split rows
      2+ rows       → split rows; fund_head_id = the first row's head (for lists)
    Amounts are checked (each > 0, no head twice); problem_for() checks the total.
    Raises FundHeadError.
    """
    if "fundHeadSplit" not in (data or {}):
        return
    rows = []
    for r in data.get("fundHeadSplit") or []:
        hid, amt = (r or {}).get("headId"), (r or {}).get("amount")
        if not hid and not amt:
            continue
        try:
            hid, amt = int(hid), money(amt)
        except (TypeError, ValueError, ArithmeticError):
            raise FundHeadError("Each split row needs a fund head and an amount")
        if amt <= 0:
            raise FundHeadError("Each split amount must be more than 0")
        if any(h == hid for h, _ in rows):
            h = db.session.get(FundHead, hid)
            raise FundHeadError(f"'{h.path() if h else hid}' appears twice in the split — merge the amounts")
        rows.append((hid, amt))
    splits = doc.fund_splits
    if len(rows) <= 1:
        splits[:] = []
        if rows:
            doc.fund_head_id = rows[0][0]
        elif "fundHeadId" not in data:      # an empty split clears the head unless fundHeadId says otherwise
            doc.fund_head_id = None
        return
    splits[:] = [FundHeadAllocation(head_id=h, amount=a, sl_no=i) for i, (h, a) in enumerate(rows, start=1)]
    doc.fund_head_id = rows[0][0]


def split_payload(doc):
    """What the form shows: [{headId, path, amount}] (one row for a single-head document)."""
    out = []
    for a in getattr(doc, "fund_splits", None) or []:
        h = a.head or db.session.get(FundHead, a.head_id)
        out.append({"headId": a.head_id, "path": h.path() if h else None, "amount": float(a.amount)})
    if not out and doc.fund_head_id:
        h = doc.fund_head or db.session.get(FundHead, doc.fund_head_id)
        out.append({"headId": doc.fund_head_id, "path": h.path() if h else None, "amount": float(doc_amount(doc))})
    return out

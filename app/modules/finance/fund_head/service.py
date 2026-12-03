"""
Fund Heads — tree, balances, statement, and Fund Head Transfers (loan /
repayment / transfer between heads, with level-wise approval).

Permissions (project_guard RULES):
  /finance/fund-head            EDIT on fund_head, receipt or payment in the
                                projectCode sent (heads are created from the
                                receipt / payment pop-up too)
  /finance/fund-head/transfer   EDIT on fund_head in the transfer's project;
                                creating also needs the creator role and
                                approve / reback / reject the approver role
                                (approval path module 'fund_head').
"""
import uuid as _uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError

from app.extensions import db
from app.models.bankCash import BankCash
from app.models.fundHead import (
    FundHead, FundHeadAdjustment, FundHeadAllocation, FundHeadEntry, FundHeadShare, FundHeadTransfer,
)
from app.modules.work_flow import (
    create_history, get_approval_steps, get_first_approver, get_gap_level, get_history,
    get_my_approval_status, get_next_approver, is_creator, is_current_approver,
)
from app.response import res
from app.utils.date_utils import created_ts

from .ledger import (
    FundHeadError, apply_split, fmt_inr, head_balances, loan_outstanding, money, problem_for, split_payload,
)

MODULE = "fund_head"
SOURCE_LABELS = {"sale_receipt": "Sale Receipt", "bill_payment": "Bill Payment",
                 "fund_head_transfer": "Head Transfer", "fund_head_adjustment": "Manual Adjustment"}


def _f(d):
    return float(d or 0)


def _fmt_date(d):
    if d is None:
        return None
    if isinstance(d, datetime):
        return d.strftime("%Y-%m-%d %H:%M")
    return d.strftime("%Y-%m-%d")


def _parse_date(s):
    if not s:
        return None
    try:
        return datetime.strptime(str(s)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _bal_json(b):
    return {"in": _f(b["in"]), "out": _f(b["out"]), "balance": _f(b["posted"]),
            "reserved": _f(b["reserved"]), "available": _f(b["available"])}


def _bank_label(bc):
    if not bc:
        return None
    return f"{bc.bank_code} - {bc.bank_name or bc.bank_holder_name or ''}".strip(" -")


# ══════════════════════════════════════════════════════════════════
# 1. TREE (pop-up + master page)
# ══════════════════════════════════════════════════════════════════

def _heads_for(bank_cash_id=None, include_shared=True, include_inactive=False):
    """Heads usable from this account: its own, shared-with-all, and roots shared with it
    (FundHeadShare) — with their sub-heads. include_shared=False → only the account's own."""
    q = FundHead.query
    if not include_inactive:
        q = q.filter(FundHead.status == "Active")
    heads = q.order_by(FundHead.sort_order, FundHead.head_name).all()
    if not bank_cash_id:
        return heads if include_shared else [h for h in heads if not h.root().is_shared]
    bid = int(bank_cash_id)
    if include_shared:
        return [h for h in heads if h.usable_from(bid)]
    return [h for h in heads if h.root().bank_cash_id == bid]


def _head_ids_usable_from(bank_cash_id):
    return [h.id for h in _heads_for(bank_cash_id, include_shared=True, include_inactive=True)]


def _order_key(h):
    return (h.sort_order or 0, h.head_name.lower(), h.id)


def build_tree(heads, amount=None):
    bal = head_balances([h.id for h in heads])
    by_parent = {}
    ids = {h.id for h in heads}
    for h in heads:
        by_parent.setdefault(h.parent_id if h.parent_id in ids else None, []).append(h)
    need = money(amount) if amount not in (None, "") else None

    def node(h):
        kids = [node(c) for c in sorted(by_parent.get(h.id, []), key=_order_key)]
        own = bal[h.id]
        total = {k: own[k] for k in own}
        for k in kids:
            for key, val in (("in", "in"), ("out", "out"), ("posted", "balance"),
                             ("reserved", "reserved"), ("available", "available")):
                total[key] += Decimal(str(k["total"][val]))
        n = {
            "id": h.id,
            "headName": h.head_name,
            "path": h.path(),
            "parentId": h.parent_id,
            "bankCashId": h.bank_cash_id,
            "bankCash": _bank_label(h.bank_cash),
            "isShared": bool(h.is_shared),
            # root only: extra accounts it is shared with (sub-heads follow their root)
            "sharedWith": [{"id": x.bank_cash_id, "label": _bank_label(x.bank_cash),
                            "type": x.bank_cash.type if x.bank_cash else None}
                           for x in sorted(h.shares, key=lambda x: x.bank_cash_id)] if h.parent_id is None else [],
            "sortOrder": h.sort_order or 0,
            "status": h.status,
            "remarks": h.remarks,
            "own": _bal_json(own),
            "total": _bal_json(total),
            "children": kids,
        }
        if need is not None:
            # a payment can only use the head's OWN available money
            n["canUse"] = h.status == "Active" and own["available"] >= need
        return n

    return [node(h) for h in sorted(by_parent.get(None, []), key=_order_key)]


def get_head_tree(args):
    try:
        bank_cash_id = args.get("bankCashId") or None
        include_shared = str(args.get("includeShared", "true")).lower() in ("1", "true", "yes")
        include_inactive = str(args.get("includeInactive", "false")).lower() in ("1", "true", "yes")
        if bank_cash_id and not BankCash.query.get(int(bank_cash_id)):
            return res("Bank / cash account not found", [], 404)
        heads = _heads_for(bank_cash_id, include_shared, include_inactive)
        tree = build_tree(heads, args.get("amount"))
        grand = {"balance": sum(n["total"]["balance"] for n in tree),
                 "reserved": sum(n["total"]["reserved"] for n in tree),
                 "available": sum(n["total"]["available"] for n in tree)}
        return res("Fund heads fetched", {"tree": tree, "totals": grand,
                                          "amount": float(args["amount"]) if args.get("amount") else None}, 200)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 2. CREATE / EDIT / DELETE HEAD
# ══════════════════════════════════════════════════════════════════

def _can_edit_fund_heads(project_code, user_id):
    """admin / super_admin, or fund_head.EDIT in the project (receipt / payment users may create heads, not money)."""
    try:
        from flask_jwt_extended import get_jwt
        if get_jwt().get("role") in ("super_admin", "admin"):
            return True
    except Exception:
        pass
    from app.middleware.project_guard import _user_has_edit
    return bool(user_id) and _user_has_edit(project_code, int(user_id), ("fund_head",))


def _sibling_name_taken(name, parent_id, bank_cash_id, is_shared, exclude_id=None):
    q = FundHead.query.filter(func.lower(FundHead.head_name) == name.lower())
    q = q.filter(FundHead.parent_id == parent_id) if parent_id else q.filter(FundHead.parent_id.is_(None))
    if not parent_id:
        q = q.filter(FundHead.is_shared.is_(True)) if is_shared else q.filter(FundHead.bank_cash_id == bank_cash_id)
    if exclude_id:
        q = q.filter(FundHead.id != exclude_id)
    return q.first() is not None


def create_head(data, user_id):
    try:
        # heads are managed on Finance › Fund Heads only (not from the receipt / payment pop-up)
        if not _can_edit_fund_heads((data.get("projectCode") or "").strip(), user_id):
            return res("Only users with edit permission on Fund Heads can create heads", [], 403)
        name = (data.get("headName") or "").strip()
        if not name:
            return res("headName required", [], 400)
        if len(name) > 150:
            return res("headName is too long (max 150)", [], 400)
        parent_id = data.get("parentId") or None
        if parent_id:
            parent = FundHead.query.get(int(parent_id))
            if not parent:
                return res("Parent head not found", [], 404)
            if parent.status != "Active":
                return res("Parent head is inactive", [], 400)
            bank_cash_id, is_shared = parent.bank_cash_id, bool(parent.is_shared)
        else:
            is_shared = bool(data.get("isShared"))
            bank_cash_id = None if is_shared else (data.get("bankCashId") or None)
            if not is_shared:
                if not bank_cash_id:
                    return res("bankCashId required (or mark the head as shared)", [], 400)
                if not BankCash.query.get(int(bank_cash_id)):
                    return res("Bank / cash account not found", [], 404)
                bank_cash_id = int(bank_cash_id)
        if _sibling_name_taken(name, int(parent_id) if parent_id else None, bank_cash_id, is_shared):
            return res(f"A head named '{name}' already exists at this level", [], 409)

        opening = money(data.get("openingBalance"))
        if opening < 0:
            return res("Opening balance cannot be negative", [], 400)
        project_code = (data.get("projectCode") or "").strip()
        if opening > 0 and not project_code:
            return res("projectCode required for an opening balance", [], 400)
        if opening > 0 and not _can_edit_fund_heads(project_code, user_id):
            return res("Only users with edit permission on Fund Heads can put an opening balance", [], 403)

        last = (db.session.query(func.max(FundHead.sort_order))
                .filter(FundHead.parent_id == (int(parent_id) if parent_id else None)) if parent_id else
                db.session.query(func.max(FundHead.sort_order)).filter(FundHead.parent_id.is_(None))).scalar()
        h = FundHead(head_name=name, parent_id=int(parent_id) if parent_id else None,
                     bank_cash_id=bank_cash_id, is_shared=is_shared, sort_order=(last or 0) + 1,
                     remarks=data.get("remarks"), status="Active", created_by=user_id, updated_by=user_id)
        db.session.add(h)
        if not parent_id and not is_shared and data.get("sharedWith"):
            err = _set_shares(h, data.get("sharedWith"), user_id)
            if err:
                db.session.rollback()
                return res(err, [], 400)
        if opening > 0:
            db.session.flush()
            db.session.add(FundHeadAdjustment(
                adjustment_no=_next_adjustment_no(), adjustment_date=date.today(), head_id=h.id,
                project_code=project_code, direction="IN", amount=opening, is_opening=True,
                reason=(data.get("openingReason") or "Opening balance").strip() or "Opening balance",
                status="Active", created_by=user_id, updated_by=user_id))
        db.session.commit()
        return res("Fund head created", {"id": h.id, "headName": h.head_name, "path": h.path(),
                                         "bankCashId": h.bank_cash_id, "isShared": h.is_shared}, 201)
    except FundHeadError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def edit_head(head_id, data, user_id):
    try:
        h = FundHead.query.get(head_id)
        if not h:
            return res("Fund head not found", [], 404)
        if "headName" in data:
            name = (data.get("headName") or "").strip()
            if not name:
                return res("headName cannot be empty", [], 400)
            if _sibling_name_taken(name, h.parent_id, h.bank_cash_id, h.is_shared, exclude_id=h.id):
                return res(f"A head named '{name}' already exists at this level", [], 409)
            h.head_name = name
        if "remarks" in data:
            h.remarks = data.get("remarks")
        if "sharedWith" in data or "isShared" in data:
            if h.parent_id is not None:
                return res("Only a top-level head can be shared — sub-heads follow their parent", [], 400)
            if not _can_edit_fund_heads(data.get("projectCode") or "", user_id):
                return res("Only users with edit permission on Fund Heads can change sharing", [], 403)
            if "isShared" in data:
                share_all = bool(data.get("isShared"))
                if not share_all and not h.bank_cash_id:
                    # a head shared with all has no home account: the first chosen account becomes it
                    picked = [int(x) for x in (data.get("sharedWith") or []) if str(x).isdigit()]
                    if not picked:
                        return res("Choose at least one bank / cash account", [], 400)
                    h.bank_cash_id = picked[0]
                h.is_shared = share_all
                for c in _descendants(h):
                    c.is_shared, c.bank_cash_id = h.is_shared, h.bank_cash_id
            err = _set_shares(h, [] if h.is_shared else data.get("sharedWith") or [], user_id)
            if err:
                db.session.rollback()
                return res(err, [], 400)
        if "status" in data:
            status = data.get("status")
            if status not in ("Active", "Inactive"):
                return res("status must be Active or Inactive", [], 400)
            if status == "Inactive" and h.status == "Active":
                b = head_balances([h.id])[h.id]
                if b["posted"] != 0 or b["reserved"] != 0:
                    return res(f"Head still holds {fmt_inr(b['posted'])} ({fmt_inr(b['reserved'])} reserved) — "
                               "move it to another head first", [], 400)
                if any(c.status == "Active" for c in h.children):
                    return res("Deactivate its sub-heads first", [], 400)
            h.status = status
        h.updated_by = user_id
        db.session.commit()
        return res("Fund head updated", {"id": h.id, "path": h.path(), "status": h.status,
                                         "isShared": bool(h.is_shared),
                                         "sharedWith": [x.bank_cash_id for x in h.shares]}, 200)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def _descendants(h):
    out, stack = [], list(h.children)
    while stack:
        c = stack.pop()
        out.append(c)
        stack.extend(c.children)
    return out


def _set_shares(h, ids, user_id):
    """Replace the extra accounts a root head is shared with (its own account is implied)."""
    want = []
    for x in ids or []:
        try:
            want.append(int(x))
        except (TypeError, ValueError):
            return "Invalid bank / cash account"
    want = sorted({x for x in want if x != h.bank_cash_id})
    if want:
        found = {b.id for b in BankCash.query.filter(BankCash.id.in_(want)).all()}
        missing = [x for x in want if x not in found]
        if missing:
            return "Bank / cash account not found"
    current = {s.bank_cash_id: s for s in h.shares}
    for bid, s in current.items():
        if bid not in want:
            h.shares.remove(s)
    for bid in want:
        if bid not in current:
            h.shares.append(FundHeadShare(bank_cash_id=bid, created_by=user_id))
    return None


def reorder_heads(data, user_id):
    """Drag & drop: { projectCode, ids: [sibling ids in the new order] } → sort_order 1..n.
    Saved in the database, so every user sees the same order until someone moves them again."""
    try:
        if not _can_edit_fund_heads(data.get("projectCode") or "", user_id):
            return res("Only users with edit permission on Fund Heads can reorder heads", [], 403)
        ids = []
        for x in data.get("ids") or []:
            try:
                ids.append(int(x))
            except (TypeError, ValueError):
                return res("ids must be head ids", [], 400)
        if not ids or len(set(ids)) != len(ids):
            return res("ids required (each once)", [], 400)
        heads = {h.id: h for h in FundHead.query.filter(FundHead.id.in_(ids)).all()}
        if len(heads) != len(ids):
            return res("Some heads were not found — refresh the page", [], 404)
        parents = {heads[i].parent_id for i in ids}
        if len(parents) != 1:
            return res("Heads can only be reordered among their own siblings", [], 400)
        for pos, i in enumerate(ids, start=1):
            heads[i].sort_order = pos
            heads[i].updated_by = user_id
        db.session.commit()
        return res("Order saved", {"ids": ids}, 200)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def delete_head(head_id, user_id, project_code=""):
    try:
        if not _can_edit_fund_heads(project_code or "", user_id):
            return res("Only users with edit permission on Fund Heads can delete heads", [], 403)
        from app.models.billPaymentReceipt import BillPaymentReceiptMaster
        from app.models.saleReceipt import SaleReceiptMaster
        h = FundHead.query.get(head_id)
        if not h:
            return res("Fund head not found", [], 404)
        if h.children:
            return res("Delete or move its sub-heads first", [], 400)
        # "Used" = a receipt, payment or transfer still points at it, or money from them is
        # still in it. Entries of documents that moved away / were deleted (reversed or released,
        # netting to 0) are history and go with the head; so do opening balances and manual
        # adjustments (the head's own setup).
        used_by = []
        E = FundHeadEntry
        posted_in, posted_out, reserved = db.session.query(
            func.coalesce(func.sum(db.case(((E.state == "POSTED") & (E.direction == "IN"), E.amount), else_=0)), 0),
            func.coalesce(func.sum(db.case(((E.state == "POSTED") & (E.direction == "OUT"), E.amount), else_=0)), 0),
            func.coalesce(func.sum(db.case(((E.state == "RESERVED") & (E.direction == "OUT"), E.amount), else_=0)), 0),
        ).filter(E.head_id == h.id, E.source_type != "fund_head_adjustment").one()
        held, res_amt = money(posted_in) - money(posted_out), money(reserved)
        if held != 0 or res_amt != 0:
            return res(f"Head still holds {fmt_inr(held)} from receipts / payments / transfers"
                       + (f" and {fmt_inr(res_amt)} reserved" if res_amt else "")
                       + " — move that money to another head first, or deactivate it", [], 400)
        def nos(rows, attr):
            vals = [getattr(r, attr) for r in rows if getattr(r, attr, None)]
            return ", ".join(vals[:3]) + (f" +{len(vals) - 3} more" if len(vals) > 3 else "")
        split = FundHeadAllocation.query.filter_by(head_id=h.id)
        rec = SaleReceiptMaster.query.filter(db.or_(
            SaleReceiptMaster.fund_head_id == h.id,
            SaleReceiptMaster.id.in_(split.filter(FundHeadAllocation.receipt_id.isnot(None))
                                     .with_entities(FundHeadAllocation.receipt_id)))).limit(10).all()
        if rec:
            used_by.append(f"receipts {nos(rec, 'receipt_no')}")
        pay = BillPaymentReceiptMaster.query.filter(db.or_(
            BillPaymentReceiptMaster.fund_head_id == h.id,
            BillPaymentReceiptMaster.id.in_(split.filter(FundHeadAllocation.payment_id.isnot(None))
                                            .with_entities(FundHeadAllocation.payment_id)))).limit(10).all()
        if pay:
            used_by.append(f"payments {nos(pay, 'receipt_no')}")
        tr = FundHeadTransfer.query.filter(db.or_(FundHeadTransfer.from_head_id == h.id,
                                                  FundHeadTransfer.to_head_id == h.id)).limit(10).all()
        if tr:
            used_by.append(f"transfers / loans {nos(tr, 'transfer_no')}")
        if used_by:
            return res(f"Head is used in {'; '.join(used_by)} — change their head or deactivate this one instead", [], 400)
        # bulk deletes: no ORM events, so the ledger hook does not try to re-post anything
        FundHeadShare.query.filter_by(head_id=h.id).delete(synchronize_session=False)
        FundHeadEntry.query.filter_by(head_id=h.id).delete(synchronize_session=False)
        n_adj = FundHeadAdjustment.query.filter_by(head_id=h.id).delete(synchronize_session=False)
        FundHead.query.filter_by(id=h.id).delete(synchronize_session=False)
        db.session.commit()
        msg = "Fund head deleted" + (f" (with its {n_adj} opening / manual adjustment{'s' if n_adj != 1 else ''})" if n_adj else "")
        return res(msg, {}, 200)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 3. STATEMENT OF ONE HEAD
# ══════════════════════════════════════════════════════════════════

def get_head_statement(head_id, args):
    try:
        h = FundHead.query.get(head_id)
        if not h:
            return res("Fund head not found", [], 404)
        from_date, to_date = _parse_date(args.get("fromDate")), _parse_date(args.get("toDate"))
        include_released = str(args.get("includeReleased", "false")).lower() in ("1", "true", "yes")

        E = FundHeadEntry
        opening = Decimal("0")
        if from_date:
            rows = db.session.query(E.direction, func.sum(E.amount)).filter(
                E.head_id == h.id, E.state == "POSTED", E.entry_date < from_date).group_by(E.direction).all()
            for d, s in rows:
                opening += money(s) if d == "IN" else -money(s)

        q = E.query.filter(E.head_id == h.id)
        if not include_released:
            q = q.filter(E.state != "RELEASED")
        if from_date:
            q = q.filter(E.entry_date >= from_date)
        if to_date:
            q = q.filter(E.entry_date <= to_date)
        running = opening
        entries = []
        for e in q.order_by(E.entry_date, E.id).all():
            amt = money(e.amount)
            if e.state == "POSTED":
                running += amt if e.direction == "IN" else -amt
            entries.append({
                "id": e.id, "date": _fmt_date(e.entry_date), "sourceType": e.source_type,
                "sourceLabel": SOURCE_LABELS.get(e.source_type, e.source_type), "sourceId": e.source_id,
                "sourceNo": e.source_no, "projectCode": e.project_code, "state": e.state,
                "isReversal": e.reverses_entry_id is not None, "isReversed": bool(e.is_reversed),
                "in": _f(amt) if e.direction == "IN" else 0.0,
                "out": _f(amt) if e.direction == "OUT" else 0.0,
                "balance": _f(running), "remarks": e.remarks, "createdTs": created_ts(e.created_at),
            })
        b = head_balances([h.id])[h.id]
        return res("Fund head statement fetched", {
            "head": {"id": h.id, "headName": h.head_name, "path": h.path(), "isShared": bool(h.is_shared),
                     "bankCash": _bank_label(h.bank_cash), "status": h.status},
            "openingBalance": _f(opening), "closingBalance": _f(running),
            "current": _bal_json(b), "entries": entries,
        }, 200)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 4. FUND HEAD TRANSFER (loan / repayment / transfer)
# ══════════════════════════════════════════════════════════════════

def _next_transfer_no():
    last = db.session.query(FundHeadTransfer.transfer_no).order_by(FundHeadTransfer.id.desc()).first()
    n = 0
    if last and last[0] and last[0][3:].isdigit():
        n = int(last[0][3:])
    return f"FHT{n + 1:05d}"


def _transfer_json(t):
    owed = None
    if t.transfer_type == "LOAN":
        owed = _f(loan_outstanding(lender_id=t.from_head_id, borrower_id=t.to_head_id))
    elif t.transfer_type == "REPAYMENT":
        owed = _f(loan_outstanding(lender_id=t.to_head_id, borrower_id=t.from_head_id))
    return {
        "id": t.id, "transferNo": t.transfer_no, "transferUuid": t.transfer_uuid,
        "transferDate": _fmt_date(t.transfer_date), "projectCode": t.project_code,
        "transferType": t.transfer_type, "amount": _f(t.amount), "reason": t.reason,
        "fromHeadId": t.from_head_id, "fromHead": t.from_head.path() if t.from_head else None,
        "toHeadId": t.to_head_id, "toHead": t.to_head.path() if t.to_head else None,
        "outstandingBetweenHeads": owed,
        "workflowStatus": t.workflow_status, "currentLevel": t.current_level, "locked": bool(t.locked),
        "createdBy": t.creator.username if t.creator else None,
        "createdAt": _fmt_date(t.created_at), "createdTs": created_ts(t.created_at),
    }


def _apply_transfer_fields(t, data):
    if "transferType" in data:
        t.transfer_type = (data.get("transferType") or "LOAN").upper()
    if "fromHeadId" in data:
        t.from_head_id = int(data["fromHeadId"]) if data.get("fromHeadId") else None
    if "toHeadId" in data:
        t.to_head_id = int(data["toHeadId"]) if data.get("toHeadId") else None
    if "amount" in data:
        t.amount = money(data.get("amount"))
    if "reason" in data:
        t.reason = data.get("reason")
    if "transferDate" in data:
        t.transfer_date = _parse_date(data.get("transferDate")) or t.transfer_date or date.today()
    # relationships may be stale after id changes
    t.from_head = FundHead.query.get(t.from_head_id) if t.from_head_id else None
    t.to_head = FundHead.query.get(t.to_head_id) if t.to_head_id else None


def create_transfer(data, user_id):
    try:
        project_code = (data.get("projectCode") or "").strip()
        if not project_code:
            return res("projectCode required", [], 400)
        if not is_creator(project_code, MODULE, user_id):
            return res("You are not authorized to create fund head transfers in this project", [], 403)
        if not (data.get("reason") or "").strip():
            return res("reason required", [], 400)
        t = FundHeadTransfer(transfer_no=_next_transfer_no(), transfer_uuid=str(_uuid.uuid4()),
                             transfer_date=date.today(), project_code=project_code,
                             workflow_status="Draft", current_level=0, locked=False, status="Active",
                             created_by=user_id, updated_by=user_id)
        with db.session.no_autoflush:
            _apply_transfer_fields(t, {"transferType": "LOAN", **data})
            problem = problem_for(t)
        if problem:
            db.session.rollback()
            return res(problem, [], 400)
        db.session.add(t)
        db.session.commit()
        return res("Fund head transfer created", _transfer_json(t), 201)
    except FundHeadError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def edit_transfer(transfer_id, data, user_id):
    try:
        t = FundHeadTransfer.query.get(transfer_id)
        if not t:
            return res("Fund head transfer not found", [], 404)
        if t.workflow_status not in ("Draft", "Reback"):
            return res("Only Draft or Reback transfers can be edited", [], 400)
        with db.session.no_autoflush:
            _apply_transfer_fields(t, data)
            t.updated_by = user_id
            problem = problem_for(t)
        if problem:
            db.session.rollback()
            return res(problem, [], 400)
        db.session.commit()
        return res("Fund head transfer updated", _transfer_json(t), 200)
    except FundHeadError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def list_transfers(args, user_id=None):
    try:
        q = FundHeadTransfer.query
        if args.get("projectCode"):
            q = q.filter(FundHeadTransfer.project_code == args["projectCode"])
        if args.get("workflowStatus"):
            q = q.filter(FundHeadTransfer.workflow_status == args["workflowStatus"])
        if args.get("headId"):
            hid = int(args["headId"])
            q = q.filter(db.or_(FundHeadTransfer.from_head_id == hid, FundHeadTransfer.to_head_id == hid))
        rows = q.order_by(FundHeadTransfer.id.desc()).all()
        out = []
        for t in rows:
            j = _transfer_json(t)
            pending = (t.workflow_status or "").startswith("Pending")
            j["canAct"] = bool(pending and user_id and
                               is_current_approver(t.project_code, MODULE, t.current_level, user_id))
            j["canEdit"] = t.workflow_status in ("Draft", "Reback") and t.created_by == user_id
            j["canDelete"] = t.workflow_status in ("Draft", "Reback", "Rejected") and t.created_by == user_id
            out.append(j)
        return res("Fund head transfers fetched", out, 200)
    except Exception as e:
        return res(str(e), [], 500)


def get_transfer(transfer_id):
    t = FundHeadTransfer.query.get(transfer_id)
    if not t:
        return res("Fund head transfer not found", [], 404)
    return res("Fund head transfer fetched", _transfer_json(t), 200)


def _commit_or_400(t, message):
    try:
        db.session.commit()
    except FundHeadError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    return res(message, {"id": t.id, "workflowStatus": t.workflow_status}, 200)


def submit_transfer(transfer_id, user_id):
    try:
        t = FundHeadTransfer.query.get(transfer_id)
        if not t:
            return res("Fund head transfer not found", [], 404)
        if t.workflow_status not in ("Draft", "Reback"):
            return res("Fund head transfer already submitted", [], 400)
        if t.workflow_status == "Reback":
            t.current_level = 0
        first = get_first_approver(t.project_code, MODULE)
        if not first:
            t.workflow_status, t.approved_by, t.final_approved_at = "Approved", user_id, datetime.utcnow()
        else:
            t.workflow_status, t.current_level = f"Pending_L{first.level_no}", first.level_no
        t.locked, t.submitted_by, t.submitted_at, t.updated_by = True, user_id, datetime.utcnow(), user_id
        problem = problem_for(t)
        if problem:
            db.session.rollback()
            return res(problem, [], 400)
        create_history(project_code=t.project_code, module_code=MODULE, record_id=t.id,
                       level_no=t.current_level, action="SUBMIT", action_by=user_id)
        return _commit_or_400(t, "Fund head transfer submitted")
    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def approve_transfer(transfer_id, user_id, comments=None):
    try:
        t = FundHeadTransfer.query.get(transfer_id)
        if not t:
            return res("Fund head transfer not found", [], 404)
        if not (t.workflow_status or "").startswith("Pending"):
            return res("Fund head transfer is not pending approval", [], 400)
        if not is_current_approver(t.project_code, MODULE, t.current_level, user_id):
            return res("You are not the current approver", [], 403)
        gap = get_gap_level(t.project_code, MODULE, t.current_level)
        if gap:
            return res(f"L{gap} is not assigned. Please assign it before approving.", [], 400)
        nxt = get_next_approver(t.project_code, MODULE, t.current_level)
        create_history(project_code=t.project_code, module_code=MODULE, record_id=t.id,
                       level_no=t.current_level, action="APPROVE" if nxt else "FINAL_APPROVE",
                       action_by=user_id, comments=comments)
        if nxt:
            t.current_level, t.workflow_status = nxt.level_no, f"Pending_L{nxt.level_no}"
        else:
            problem = None
            if t.transfer_type == "REPAYMENT":
                problem = problem_for(t)   # still owed at the moment of approval?
            if problem:
                db.session.rollback()
                return res(problem, [], 400)
            t.workflow_status, t.approved_by, t.final_approved_at = "Approved", user_id, datetime.utcnow()
        t.updated_by = user_id
        return _commit_or_400(t, "Fund head transfer approved")
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def reback_transfer(transfer_id, user_id, comments=None):
    try:
        t = FundHeadTransfer.query.get(transfer_id)
        if not t:
            return res("Fund head transfer not found", [], 404)
        if not (t.workflow_status or "").startswith("Pending"):
            return res("Fund head transfer is not pending", [], 400)
        if not comments:
            return res("Comments required for reback", [], 400)
        if not is_current_approver(t.project_code, MODULE, t.current_level, user_id):
            return res("You are not the current approver", [], 403)
        t.workflow_status, t.locked, t.correction_sent_at, t.updated_by = "Reback", False, datetime.utcnow(), user_id
        create_history(project_code=t.project_code, module_code=MODULE, record_id=t.id,
                       level_no=t.current_level, action="REBACK", action_by=user_id, comments=comments)
        return _commit_or_400(t, "Fund head transfer sent for correction")
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def reject_transfer(transfer_id, user_id, comments=None):
    try:
        t = FundHeadTransfer.query.get(transfer_id)
        if not t:
            return res("Fund head transfer not found", [], 404)
        if not (t.workflow_status or "").startswith("Pending"):
            return res("Fund head transfer is not pending", [], 400)
        if not comments:
            return res("Comments required for rejection", [], 400)
        if not is_current_approver(t.project_code, MODULE, t.current_level, user_id):
            return res("You are not the current approver", [], 403)
        t.workflow_status, t.locked, t.status = "Rejected", True, "Inactive"
        t.rejected_by, t.rejected_at, t.updated_by = user_id, datetime.utcnow(), user_id
        create_history(project_code=t.project_code, module_code=MODULE, record_id=t.id,
                       level_no=t.current_level, action="REJECT", action_by=user_id, comments=comments)
        return _commit_or_400(t, "Fund head transfer rejected")
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def delete_transfer(transfer_id, user_id):
    try:
        t = FundHeadTransfer.query.get(transfer_id)
        if not t:
            return res("Fund head transfer not found", [], 404)
        if t.workflow_status not in ("Draft", "Reback", "Rejected"):
            return res("Only Draft, Reback or Rejected transfers can be deleted", [], 400)
        db.session.delete(t)
        return _commit_or_400(t, "Fund head transfer deleted")
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def transfer_history(transfer_id):
    try:
        t = FundHeadTransfer.query.get(transfer_id)
        if not t:
            return res("Fund head transfer not found", [], 404)
        rows = get_history(MODULE, t.id)
        history = [{"id": r.id, "action": r.action, "level": r.level_no, "comments": r.comments,
                    "actionBy": r.user.username if r.user else None,
                    "createdAt": r.created_at.strftime("%Y-%m-%d %H:%M:%S") if r.created_at else None}
                   for r in rows]
        return res("History fetched", {"workflowStatus": t.workflow_status, "currentLevel": t.current_level,
                                       "approvalSteps": get_approval_steps(t.project_code, MODULE, t, rows),
                                       "history": history}, 200)
    except Exception as e:
        return res(str(e), [], 500)


def transfer_my_approval_status(transfer_id, user_id):
    t = FundHeadTransfer.query.get(transfer_id)
    if not t:
        return res("Fund head transfer not found", [], 404)
    return res("Approval status", get_my_approval_status(t.project_code, MODULE, t, user_id), 200)


# ══════════════════════════════════════════════════════════════════
# 5. LOANS OUTSTANDING BETWEEN HEADS
# ══════════════════════════════════════════════════════════════════

def get_loans(args):
    try:
        T = FundHeadTransfer
        q = T.query.filter(T.workflow_status == "Approved", T.transfer_type.in_(("LOAN", "REPAYMENT")))
        if args.get("headId"):
            hid = int(args["headId"])
            q = q.filter(db.or_(T.from_head_id == hid, T.to_head_id == hid))
        pairs = {}
        for t in q.all():
            lender, borrower = (t.from_head_id, t.to_head_id) if t.transfer_type == "LOAN" else (t.to_head_id, t.from_head_id)
            p = pairs.setdefault((lender, borrower), {"lent": Decimal("0"), "repaid": Decimal("0")})
            p["lent" if t.transfer_type == "LOAN" else "repaid"] += money(t.amount)
        heads = {h.id: h for h in FundHead.query.filter(
            FundHead.id.in_({i for k in pairs for i in k} or {-1})).all()}
        rows = []
        for (lender, borrower), p in pairs.items():
            out = p["lent"] - p["repaid"]
            if out == 0 and str(args.get("includeSettled", "false")).lower() not in ("1", "true", "yes"):
                continue
            rows.append({"lenderHeadId": lender, "lenderHead": heads[lender].path() if lender in heads else None,
                         "borrowerHeadId": borrower, "borrowerHead": heads[borrower].path() if borrower in heads else None,
                         "lent": _f(p["lent"]), "repaid": _f(p["repaid"]), "outstanding": _f(out)})
        rows.sort(key=lambda r: -r["outstanding"])
        return res("Loans between heads fetched", rows, 200)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 6. MANUAL BALANCE ADJUSTMENTS (opening balance / correction)
# ══════════════════════════════════════════════════════════════════

def _next_adjustment_no():
    last = db.session.query(FundHeadAdjustment.adjustment_no).order_by(FundHeadAdjustment.id.desc()).first()
    n = int(last[0][3:]) if last and last[0] and last[0][3:].isdigit() else 0
    return f"FHA{n + 1:05d}"


def _adjustment_json(a):
    return {
        "id": a.id, "adjustmentNo": a.adjustment_no, "adjustmentDate": _fmt_date(a.adjustment_date),
        "headId": a.head_id, "head": a.head.path() if a.head else None, "projectCode": a.project_code,
        "direction": a.direction, "amount": _f(a.amount), "reason": a.reason, "isOpening": bool(a.is_opening),
        "status": a.status, "reversalReason": a.reversal_reason, "reversedAt": _fmt_date(a.reversed_at),
        "createdBy": a.creator.username if a.creator else None, "createdTs": created_ts(a.created_at),
    }


def create_adjustment(data, user_id):
    """
    { projectCode, headId, direction IN|OUT, amount, reason }  — or
    { projectCode, headId, setAvailable, reason }  sets the head's available
    money to that figure (the difference is posted as IN or OUT).
    """
    try:
        project_code = (data.get("projectCode") or "").strip()
        if not project_code:
            return res("projectCode required", [], 400)
        reason = (data.get("reason") or "").strip()
        if not reason:
            return res("reason required", [], 400)
        head = FundHead.query.get(int(data.get("headId") or 0))
        if not head:
            return res("Fund head not found", [], 404)
        if head.status != "Active":
            return res(f"Fund head '{head.path()}' is inactive", [], 400)

        if data.get("setAvailable") not in (None, ""):
            target = money(data.get("setAvailable"))
            if target < 0:
                return res("Available balance cannot be negative", [], 400)
            now = head_balances([head.id])[head.id]["available"]
            diff = target - now
            if diff == 0:
                return res(f"'{head.path()}' already has {fmt_inr(target)} available — nothing to adjust", [], 400)
            direction, amount = ("IN", diff) if diff > 0 else ("OUT", -diff)
        else:
            direction = (data.get("direction") or "").upper()
            amount = money(data.get("amount"))
            if direction not in ("IN", "OUT"):
                return res("direction must be IN (add) or OUT (reduce)", [], 400)
            if amount <= 0:
                return res("Amount must be more than zero", [], 400)

        a = FundHeadAdjustment(adjustment_no=_next_adjustment_no(),
                               adjustment_date=_parse_date(data.get("adjustmentDate")) or date.today(),
                               head_id=head.id, project_code=project_code, direction=direction, amount=amount,
                               reason=reason, status="Active", created_by=user_id, updated_by=user_id)
        a.head = head
        problem = problem_for(a)
        if problem:
            return res(problem, [], 400)
        db.session.add(a)
        db.session.commit()
        return res("Balance adjusted", _adjustment_json(a), 201)
    except FundHeadError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def list_adjustments(args):
    try:
        q = FundHeadAdjustment.query
        if args.get("headId"):
            q = q.filter(FundHeadAdjustment.head_id == int(args["headId"]))
        if args.get("bankCashId"):
            bid = int(args["bankCashId"])
            q = q.filter(FundHeadAdjustment.head_id.in_(_head_ids_usable_from(bid) or [0]))
        if args.get("status"):
            q = q.filter(FundHeadAdjustment.status == args["status"])
        rows = q.order_by(FundHeadAdjustment.id.desc()).all()
        return res("Adjustments fetched", [_adjustment_json(a) for a in rows], 200)
    except Exception as e:
        return res(str(e), [], 500)


def delete_adjustment(adjustment_id, data, user_id):
    """'Delete' = reverse: status Reversed, the head gets the opposite entry. Record kept for audit."""
    try:
        a = FundHeadAdjustment.query.get(adjustment_id)
        if not a:
            return res("Adjustment not found", [], 404)
        if a.status == "Reversed":
            return res("Adjustment is already deleted (reversed)", [], 409)
        a.status, a.reversed_by, a.reversed_at = "Reversed", user_id, datetime.utcnow()
        a.reversal_reason = (data.get("reason") or "").strip() or "Deleted"
        a.updated_by = user_id
        problem = problem_for(a)
        if problem:
            db.session.rollback()
            return res(problem, [], 400)
        db.session.commit()
        return res("Adjustment deleted (reversed)", _adjustment_json(a), 200)
    except FundHeadError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 7. CHANGE ONLY THE FUND HEAD ON A SUBMITTED / APPROVED DOCUMENT
#    (switch: app_setting 'fund_head_change_after_submit' — on until turned off)
# ══════════════════════════════════════════════════════════════════

CHANGE_AFTER_SUBMIT_KEY = "fund_head_change_after_submit"


def change_after_submit_enabled():
    from app.models.issueTracker import AppSetting
    row = db.session.get(AppSetting, CHANGE_AFTER_SUBMIT_KEY)
    return True if row is None or row.value is None else bool(row.value)


def _role():
    try:
        from flask_jwt_extended import get_jwt
        return get_jwt().get("role")
    except Exception:
        return None


def get_settings():
    return res("Fund head settings", {
        "changeHeadAfterSubmit": change_after_submit_enabled(),
        "canChangeSettings": _role() in ("admin", "super_admin"),
    }, 200)


def update_settings(data, user_id):
    from app.models.issueTracker import AppSetting
    if _role() not in ("admin", "super_admin"):
        return res("Only admin can change this", [], 403)
    if "changeHeadAfterSubmit" not in data:
        return res("changeHeadAfterSubmit is required", [], 400)
    row = db.session.get(AppSetting, CHANGE_AFTER_SUBMIT_KEY) or AppSetting(key=CHANGE_AFTER_SUBMIT_KEY)
    row.value = bool(data["changeHeadAfterSubmit"])
    row.updated_by = user_id
    row.updated_at = datetime.utcnow()
    db.session.add(row)
    db.session.commit()
    return res("Turned on" if row.value else "Turned off", {"changeHeadAfterSubmit": row.value}, 200)


_CHANGE_SOURCES = {
    # source_type: (model path, page code that may change it, history module)
    "bill_payment": ("app.models.billPaymentReceipt:BillPaymentReceiptMaster", "payment", "payment"),
    "sale_receipt": ("app.models.saleReceipt:SaleReceiptMaster", "receipt", None),
}


def change_document_head(data, user_id):
    """
    { sourceType: bill_payment | sale_receipt, sourceId, fundHeadId, reason? }
    Changes ONLY the fund head of the document — allowed on a submitted /
    approved document while the switch is on (Draft / Reback documents are
    edited normally). Money moves to the new head: a reservation moves, a
    posted amount is reversed on the old head and posted on the new one.
    """
    import importlib
    try:
        st = data.get("sourceType")
        if st not in _CHANGE_SOURCES:
            return res("sourceType must be bill_payment or sale_receipt", [], 400)
        path, page, history_module = _CHANGE_SOURCES[st]
        mod, cls = path.split(":")
        Model = getattr(importlib.import_module(mod), cls)
        doc = db.session.get(Model, int(data.get("sourceId") or 0))
        if not doc:
            return res("Document not found", [], 404)

        locked = st == "bill_payment" and (doc.workflow_status or "Draft") not in ("Draft", "Reback")
        if locked and not change_after_submit_enabled():
            return res("Changing the fund head after submit / approval is switched off", [], 403)
        if st == "bill_payment" and doc.workflow_status in ("Rejected", "Cancelled"):
            return res(f"Payment is {doc.workflow_status} — nothing to change", [], 400)

        if _role() not in ("admin", "super_admin"):
            from app.middleware.project_guard import _user_has_edit
            if not (user_id and _user_has_edit(doc.project_code, int(user_id), (page, "fund_head"))):
                return res(f"You do not have edit permission for this page in project {doc.project_code}", [], 403)

        def describe(parts):
            return " + ".join(f"{p['path']} {fmt_inr(p['amount'])}" for p in parts) if len(parts) > 1 \
                else (parts[0]["path"] if parts else "—")

        before = split_payload(doc)
        if "fundHeadSplit" in data:          # one head or several (split)
            try:
                apply_split(doc, data)
            except FundHeadError as e:
                db.session.rollback()
                return res(str(e), [], 400)
            doc.fund_head = db.session.get(FundHead, doc.fund_head_id) if doc.fund_head_id else None
        else:
            new_id = int(data["fundHeadId"]) if data.get("fundHeadId") else None
            doc.fund_splits[:] = []
            doc.fund_head_id = new_id
            doc.fund_head = db.session.get(FundHead, new_id) if new_id else None
        after = split_payload(doc)
        if [(p["headId"], p["amount"]) for p in before] == [(p["headId"], p["amount"]) for p in after]:
            db.session.rollback()
            return res("That is already the fund head of this document", [], 400)
        doc.updated_by = user_id
        problem = problem_for(doc, require_head=False)
        if problem:
            db.session.rollback()
            return res(problem, [], 400)

        # write the change (and its ledger entries) first: a failing history row below must
        # only lose the history row, not the head change itself
        db.session.flush()
        if history_module:
            from app.modules.work_flow import create_history
            sp = db.session.begin_nested()
            try:
                create_history(project_code=doc.project_code, module_code=history_module, record_id=doc.id,
                               level_no=getattr(doc, "current_level", None), action="FUND_HEAD_CHANGED",
                               action_by=user_id,
                               comments=f"Fund head: {describe(before)} → {describe(after)}"
                                        + (f". {data['reason']}" if data.get("reason") else ""))
                db.session.flush()
                sp.commit()
            except Exception:
                sp.rollback()

        db.session.commit()
        return res("Fund head changed", {"sourceType": st, "sourceId": doc.id, "fundHeadId": doc.fund_head_id,
                                         "fundHead": doc.fund_head.path() if doc.fund_head else None,
                                         "fundHeadSplit": after}, 200)
    except FundHeadError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)

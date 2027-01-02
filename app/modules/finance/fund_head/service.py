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
                                A loan between projects is raised by the BORROWING
                                project and approved by the LENDING project.

Balances are per project and per bank / cash account (a shared head has separate
money in each account): pass projectCode + bankCashId to see what can be spent;
without one of them the figures are added together, for display only.
"""
import uuid as _uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError

from app.extensions import db
from app.utils.pagination import paginate_query
from app.models.bankCash import BankCash, BankCashProject
from app.models.fundHead import (
    FundHead, FundHeadAdjustment, FundHeadAllocation, FundHeadEntry, FundHeadPercent, FundHeadShare, FundHeadTransfer,
)
from app.models.project import Project
from app.modules.work_flow import (
    create_history, get_approval_steps, get_first_approver, get_gap_level, get_history,
    get_my_approval_status, get_next_approver, is_creator, is_current_approver,
)
from app.response import res
from app.utils.date_utils import parse_entry_date, today_ist
from app.utils.date_utils import created_ts

from .ledger import (
    FundHeadError, account_balances, account_for, apply_split, bank_label, fmt_inr, head_balances, loan_outstanding, money,
    problem_for, split_payload,
)
from .loans import (
    HUNDRED, apply_receipt_parts, default_parts, existing_repayments, next_transfer_no, percent_rows,
    plan_repayments, repayments_for_edit,
)
from app.utils.row_lock import locked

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


def _order_key(h):
    return (h.sort_order or 0, h.head_name.lower(), h.id)


def _own_effect(source_type, source_id, project_code, bank_cash_id):
    """
    {head_id: what this saved receipt / payment itself added to (+) or took from (-) the head's available money}.
    The part of a receipt that repaid a loan is left out: it moved on to the lender at once.
    """
    if source_type not in ("sale_receipt", "bill_payment") or not source_id:
        return {}
    source_id, out = int(source_id), {}
    for (hid, *_), b in account_balances(only=(source_type, source_id), project_code=project_code,
                                         bank_cash_id=bank_cash_id).items():
        out[hid] = out.get(hid, Decimal("0")) + b["available"]
    if source_type == "sale_receipt" and out:
        from app.models.saleReceipt import SaleReceiptMaster
        receipt = db.session.get(SaleReceiptMaster, source_id)
        for a in (receipt.fund_splits if receipt else []):
            if a.is_loan_repayment and a.head_id in out:
                out[a.head_id] -= money(a.amount)
    return out


def build_tree(heads, amount=None, project_code=None, bank_cash_id=None, own_effect=None):
    """`own_effect` (see _own_effect): the document being looked at, so `before` = available without it."""
    bal = head_balances([h.id for h in heads], project_code, bank_cash_id)
    own_effect = own_effect or {}
    by_parent = {}
    ids = {h.id for h in heads}
    for h in heads:
        by_parent.setdefault(h.parent_id if h.parent_id in ids else None, []).append(h)
    need = money(amount) if amount not in (None, "") else None

    def node(h):
        kids = [node(c) for c in sorted(by_parent.get(h.id, []), key=_order_key)]
        own = bal[h.id]
        before = own["available"] - own_effect.get(h.id, Decimal("0"))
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
            "bankCash": bank_label(h.bank_cash),
            "isShared": bool(h.is_shared),
            # root only: extra accounts it is shared with (sub-heads follow their root)
            "sharedWith": [{"id": x.bank_cash_id, "label": bank_label(x.bank_cash),
                            "type": x.bank_cash.type if x.bank_cash else None}
                           for x in sorted(h.shares, key=lambda x: x.bank_cash_id)] if h.parent_id is None else [],
            "sortOrder": h.sort_order or 0,
            "status": h.status,
            "remarks": h.remarks,
            "own": _bal_json(own),
            "before": _f(before),
            "total": _bal_json(total),
            "children": kids,
        }
        if need is not None:
            # a payment can only use the head's OWN available money, in this account
            n["canUse"] = h.status == "Active" and before >= need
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
        project_code = (args.get("projectCode") or "").strip() or None
        effect = _own_effect(args.get("sourceType"), args.get("sourceId"), project_code, bank_cash_id)
        tree = build_tree(heads, args.get("amount"), project_code, bank_cash_id, effect)
        grand = {"balance": sum(n["total"]["balance"] for n in tree),
                 "reserved": sum(n["total"]["reserved"] for n in tree),
                 "available": sum(n["total"]["available"] for n in tree)}
        grand["before"] = _f(money(grand["available"]) - sum((effect.get(h.id, Decimal("0")) for h in heads), Decimal("0")))
        return res("Fund heads fetched", {"tree": tree, "totals": grand, "projectCode": project_code,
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
                adjustment_no=_next_adjustment_no(), adjustment_date=today_ist(), head_id=h.id,
                bank_cash_id=account_for([h], data.get("openingBankCashId") or (None if h.root().is_shared else bank_cash_id)),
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
            err = _set_shares(h, [] if h.is_shared else data.get("sharedWith") or [], user_id) or _money_left_outside(h)
            if err:
                db.session.rollback()
                return res(err, [], 400)
        if "status" in data:
            status = data.get("status")
            if status not in ("Active", "Inactive"):
                return res("status must be Active or Inactive", [], 400)
            if status == "Inactive" and h.status == "Active":
                for (_, proj, bank), b in account_balances([h.id]).items():
                    if b["posted"] != 0 or b["reserved"] != 0:
                        return res(f"Head still holds {fmt_inr(b['posted'])} ({fmt_inr(b['reserved'])} reserved) "
                                   f"in project {proj}{_in_bank(bank)} — move it to another head first", [], 400)
                if any(p["lent"] != p["repaid"] for p in _loan_pairs(h.id).values()):
                    return res("Head still has an unpaid loan — repay it first", [], 400)
                used = _percent_projects(h.id)
                if used:
                    return res(f"Head is in the percentage split of {used} — take it out of the split first", [], 400)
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


def _percent_projects(head_id):
    rows = db.session.query(FundHeadPercent.project_code).filter_by(head_id=head_id).distinct().all()
    return ", ".join(sorted(p for p, in rows))


def _in_bank(bank_cash_id):
    return f", {bank_label(db.session.get(BankCash, bank_cash_id))}" if bank_cash_id else ""


def _money_left_outside(root):
    """A head cannot stop being used in an account while it (or a sub-head) still has money there."""
    allowed = root.bank_ids()
    if allowed is None:
        return None
    heads = {x.id: x for x in [root] + _descendants(root)}
    with db.session.no_autoflush:
        for (hid, proj, bank), b in account_balances(list(heads)).items():
            if bank and bank not in allowed and (b["posted"] != 0 or b["reserved"] != 0):
                return (f"'{heads[hid].path()}' still has {fmt_inr(b['posted'])} ({fmt_inr(b['reserved'])} reserved) "
                        f"in project {proj}{_in_bank(bank)} — bring it to zero before removing that account")
        loan = next((t for t in FundHeadTransfer.query.filter(
            FundHeadTransfer.transfer_type == "LOAN", FundHeadTransfer.workflow_status == "Approved",
            db.or_(FundHeadTransfer.from_head_id.in_(list(heads)), FundHeadTransfer.to_head_id.in_(list(heads))))
            if t.bank_cash_id and t.bank_cash_id not in allowed and loan_outstanding(
                (t.from_head_id, t.project_code, t.bank_cash_id), (t.to_head_id, t.to_project_code, t.bank_cash_id)) > 0), None)
    if loan:
        return f"Loan {loan.transfer_no} is still unpaid{_in_bank(loan.bank_cash_id)} — repay it before removing that account"
    return None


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
        in_split = _percent_projects(h.id)
        if in_split:
            used_by.append(f"the percentage split of {in_split}")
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

        project_code = (args.get("projectCode") or "").strip() or None
        bank = BankCash.query.get(int(args["bankCashId"])) if args.get("bankCashId") else None

        E = FundHeadEntry
        mine = [E.head_id == h.id] + ([E.project_code == project_code] if project_code else []) \
            + ([E.bank_cash_id == bank.id] if bank else [])
        opening = Decimal("0")
        if from_date:
            rows = db.session.query(E.direction, func.sum(E.amount)).filter(
                *mine, E.state == "POSTED", E.entry_date < from_date).group_by(E.direction).all()
            for d, s in rows:
                opening += money(s) if d == "IN" else -money(s)

        q = E.query.filter(*mine)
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
                "bankCash": bank_label(e.bank_cash),
                "isReversal": e.reverses_entry_id is not None, "isReversed": bool(e.is_reversed),
                "in": _f(amt) if e.direction == "IN" else 0.0,
                "out": _f(amt) if e.direction == "OUT" else 0.0,
                "balance": _f(running), "remarks": e.remarks, "createdTs": created_ts(e.created_at),
            })
        b = head_balances([h.id], project_code, bank.id if bank else None)[h.id]
        return res("Fund head statement fetched", {
            "projectCode": project_code, "bankCashId": bank.id if bank else None, "bankCash": bank_label(bank),
            "head": {"id": h.id, "headName": h.head_name, "path": h.path(), "isShared": bool(h.is_shared),
                     "bankCash": bank_label(h.bank_cash), "status": h.status},
            "openingBalance": _f(opening), "closingBalance": _f(running),
            "current": _bal_json(b), "entries": entries,
        }, 200)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 4. FUND HEAD TRANSFER (loan / repayment / transfer)
# ══════════════════════════════════════════════════════════════════

def _transfer_json(t):
    owed = None
    src = (t.from_head_id, t.project_code, t.bank_cash_id)
    dst = (t.to_head_id, t.to_project_code, t.bank_cash_id)
    if t.transfer_type == "LOAN":
        owed = _f(loan_outstanding(lender=src, borrower=dst))
    elif t.transfer_type == "REPAYMENT":
        owed = _f(loan_outstanding(lender=dst, borrower=src))
    return {
        "id": t.id, "transferNo": t.transfer_no, "transferUuid": t.transfer_uuid,
        "transferDate": _fmt_date(t.transfer_date), "projectCode": t.project_code,
        "fromProjectCode": t.project_code, "toProjectCode": t.to_project_code,
        "isInterProject": t.is_inter_project, "isAuto": t.auto_receipt_id is not None,
        "transferType": t.transfer_type, "amount": _f(t.amount), "reason": t.reason,
        "fromHeadId": t.from_head_id, "fromHead": t.from_head.path() if t.from_head else None,
        "toHeadId": t.to_head_id, "toHead": t.to_head.path() if t.to_head else None,
        "bankCashId": t.bank_cash_id, "bankCash": bank_label(t.bank_cash),
        "outstandingBetweenHeads": owed,
        "workflowStatus": t.workflow_status, "currentLevel": t.current_level, "locked": bool(t.locked),
        "createdBy": t.creator.username if t.creator else None,
        "createdAt": _fmt_date(t.created_at), "createdTs": created_ts(t.created_at),
    }


def _apply_transfer_fields(t, data):
    """
    bankCashId = the account whose money moves (needed when both heads are used in several accounts).
    projectCode = the project raising it. otherProjectCode (optional) = the other project:
    the lender of a LOAN, or who is paid back by a REPAYMENT. Default: the same project.
    """
    own = t.request_project_code if t.to_project_code else t.project_code
    other = t.project_code if t.transfer_type == "LOAN" else t.to_project_code
    if "transferType" in data:
        t.transfer_type = (data.get("transferType") or "LOAN").upper()
    if "otherProjectCode" in data:
        other = (data.get("otherProjectCode") or "").strip() or own
        if other != own and not Project.query.filter_by(project_code=other).first():
            raise FundHeadError(f"Project {other} not found")
    other = other or own
    t.project_code, t.to_project_code = (other, own) if t.transfer_type == "LOAN" else (own, other)
    if "fromHeadId" in data:
        t.from_head_id = int(data["fromHeadId"]) if data.get("fromHeadId") else None
    if "toHeadId" in data:
        t.to_head_id = int(data["toHeadId"]) if data.get("toHeadId") else None
    if "amount" in data:
        t.amount = money(data.get("amount"))
    if "reason" in data:
        t.reason = data.get("reason")
    if "transferDate" in data:
        t.transfer_date = parse_entry_date(data.get("transferDate"), "Transfer date") or t.transfer_date or today_ist()
    # relationships may be stale after id changes
    t.from_head = FundHead.query.get(t.from_head_id) if t.from_head_id else None
    t.to_head = FundHead.query.get(t.to_head_id) if t.to_head_id else None
    if t.from_head and t.to_head:
        given = data.get("bankCashId")
        if not given and t.bank_cash_id and t.from_head.usable_from(t.bank_cash_id) and t.to_head.usable_from(t.bank_cash_id):
            given = t.bank_cash_id
        a, b = t.from_head.bank_ids(), t.to_head.bank_ids()
        if a is None or b is None or a & b:       # else problem_for says the heads belong to different accounts
            t.bank_cash_id = account_for([t.from_head, t.to_head], given)
        t.bank_cash = db.session.get(BankCash, t.bank_cash_id) if t.bank_cash_id else None


def create_transfer(data, user_id):
    try:
        project_code = (data.get("projectCode") or "").strip()
        if not project_code:
            return res("projectCode required", [], 400)
        if not is_creator(project_code, MODULE, user_id):
            return res("You are not authorized to create fund head transfers in this project", [], 403)
        if not (data.get("reason") or "").strip():
            return res("reason required", [], 400)
        t = FundHeadTransfer(transfer_no=next_transfer_no(), transfer_uuid=str(_uuid.uuid4()),
                             transfer_date=today_ist(), project_code=project_code,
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
        t = locked(FundHeadTransfer, transfer_id)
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
            q = q.filter(db.or_(FundHeadTransfer.project_code == args["projectCode"],
                                FundHeadTransfer.to_project_code == args["projectCode"]))
        if args.get("workflowStatus"):
            q = q.filter(FundHeadTransfer.workflow_status == args["workflowStatus"])
        if args.get("headId"):
            hid = int(args["headId"])
            q = q.filter(db.or_(FundHeadTransfer.from_head_id == hid, FundHeadTransfer.to_head_id == hid))
        rows = paginate_query(q.order_by(FundHeadTransfer.id.desc()))[0]
        out = []
        approver_of = {}                    # (project, level) -> is this user its approver
        for t in rows:
            j = _transfer_json(t)
            pending = (t.workflow_status or "").startswith("Pending")
            step = (t.project_code, t.current_level)
            if pending and user_id and step not in approver_of:
                approver_of[step] = is_current_approver(t.project_code, MODULE, t.current_level, user_id)
            j["canAct"] = bool(pending and user_id and approver_of[step])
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
        t = locked(FundHeadTransfer, transfer_id)
        if not t:
            return res("Fund head transfer not found", [], 404)
        if t.workflow_status not in ("Draft", "Reback"):
            return res("Fund head transfer already submitted", [], 400)
        if t.workflow_status == "Reback":
            t.current_level = 0
        problem = problem_for(t)
        if problem:
            db.session.rollback()
            return res(problem, [], 400)
        first = get_first_approver(t.project_code, MODULE)
        if not first and t.is_inter_project and t.transfer_type == "LOAN":
            db.session.rollback()
            return res(f"Project {t.project_code} has no approver for Fund Heads — "
                       "add one in its approval path before borrowing from it", [], 400)
        if not first:
            t.workflow_status, t.approved_by, t.final_approved_at = "Approved", user_id, datetime.utcnow()
        else:
            t.workflow_status, t.current_level = f"Pending_L{first.level_no}", first.level_no
        t.locked, t.submitted_by, t.submitted_at, t.updated_by = True, user_id, datetime.utcnow(), user_id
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
        t = locked(FundHeadTransfer, transfer_id)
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
        t = locked(FundHeadTransfer, transfer_id)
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
        t = locked(FundHeadTransfer, transfer_id)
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
        t = locked(FundHeadTransfer, transfer_id)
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

def _loan_pairs(head_id=None, project_code=None):
    """{(lender, borrower): {"lent", "repaid"}}, lender / borrower = (head_id, project_code, bank_cash_id). Approved only."""
    T = FundHeadTransfer
    q = T.query.filter(T.workflow_status == "Approved", T.transfer_type.in_(("LOAN", "REPAYMENT")))
    if head_id:
        q = q.filter(db.or_(T.from_head_id == head_id, T.to_head_id == head_id))
    if project_code:
        q = q.filter(db.or_(T.project_code == project_code, T.to_project_code == project_code))
    pairs = {}
    for t in q.all():
        src = (t.from_head_id, t.project_code, t.bank_cash_id)
        dst = (t.to_head_id, t.to_project_code, t.bank_cash_id)
        loan = t.transfer_type == "LOAN"
        p = pairs.setdefault((src, dst) if loan else (dst, src), {"lent": Decimal("0"), "repaid": Decimal("0")})
        p["lent" if loan else "repaid"] += money(t.amount)
    return pairs


def get_loans(args):
    """?headId&projectCode (as lender or borrower)&includeSettled"""
    try:
        pairs = _loan_pairs(int(args["headId"]) if args.get("headId") else None, args.get("projectCode") or None)
        heads = {h.id: h for h in FundHead.query.filter(
            FundHead.id.in_({side[0] for k in pairs for side in k} or {-1})).all()}
        banks = {b.id: bank_label(b) for b in BankCash.query.filter(BankCash.id.in_({k[0][2] for k in pairs} - {None} or {-1}))}
        rows = []
        for (lender, borrower), p in pairs.items():
            out = p["lent"] - p["repaid"]
            if out == 0 and str(args.get("includeSettled", "false")).lower() not in ("1", "true", "yes"):
                continue
            rows.append({"lenderHeadId": lender[0], "lenderHead": heads[lender[0]].path() if lender[0] in heads else None,
                         "lenderProjectCode": lender[1],
                         "bankCashId": lender[2], "bankCash": banks.get(lender[2]),
                         "borrowerHeadId": borrower[0],
                         "borrowerHead": heads[borrower[0]].path() if borrower[0] in heads else None,
                         "borrowerProjectCode": borrower[1], "isInterProject": lender[1] != borrower[1],
                         "lent": _f(p["lent"]), "repaid": _f(p["repaid"]), "outstanding": _f(out)})
        rows.sort(key=lambda r: -r["outstanding"])
        return res("Loans between heads fetched", rows, 200)
    except Exception as e:
        return res(str(e), [], 500)


def get_breakdown(args):
    """
    Every head's money by account and by project, for the tables on the Fund Heads page.
    ?projectCode (blank = all projects)

      heads  tree order, depth for indenting; bankIds = accounts it can be used from (None = every one)
      cells  own money of head × account × project (bankId None = old entries without an account)
      loans  still owed, with both sides and the account it was made in
    """
    try:
        project = (args.get("projectCode") or "").strip() or None
        heads = {h.id: h for h in FundHead.query.all()}
        cells = [{"headId": hid, "bankId": bid, "projectCode": proj, "balance": _f(b["posted"]),
                  "reserved": _f(b["reserved"]), "available": _f(b["available"])}
                 for (hid, proj, bid), b in account_balances(project_code=project).items() if b["posted"] or b["reserved"]]

        labels = {b.id: bank_label(b) for b in BankCash.query.all()}
        loans = []
        for (lender, borrower), p in _loan_pairs(project_code=project).items():
            out = p["lent"] - p["repaid"]
            if out == 0:
                continue
            side = lambda x: {"headId": x[0], "head": heads[x[0]].path(), "projectCode": x[1],
                              "bankId": x[2], "bank": labels.get(x[2])}
            loans.append({"lender": side(lender), "borrower": side(borrower), "lent": _f(p["lent"]),
                          "repaid": _f(p["repaid"]), "outstanding": _f(out)})
        loans.sort(key=lambda r: -r["outstanding"])

        # columns: accounts that hold money, plus (one project) every active account of that project
        bank_ids = {c["bankId"] for c in cells if c["bankId"]} | {
            r[s]["bankId"] for r in loans for s in ("lender", "borrower")
            if r[s]["bankId"] and (not project or r[s]["projectCode"] == project)}
        if project:
            bank_ids |= {b for (b,) in db.session.query(BankCash.id).join(
                BankCashProject, BankCashProject.bank_cash_id == BankCash.id).join(
                Project, Project.id == BankCashProject.project_id).filter(
                Project.project_code == project, BankCash.status == "Active")}
        banks = BankCash.query.filter(BankCash.id.in_(bank_ids or {-1})).all()
        banks.sort(key=lambda b: (b.type == "CASH", (bank_label(b) or "").lower()))

        # rows: active heads usable from those accounts, and any head with money or a loan, with their parents
        used = {c["headId"] for c in cells} | {r[s]["headId"] for r in loans for s in ("lender", "borrower")
                                               if not project or r[s]["projectCode"] == project}
        usable = {h.id: h.bank_ids() for h in heads.values()}
        keep = set()
        for h in heads.values():
            if h.id in used or (h.status == "Active" and (usable[h.id] is None or usable[h.id] & bank_ids)):
                while h is not None and h.id not in keep:
                    keep.add(h.id)
                    h = heads.get(h.parent_id)
        kids = {}
        for hid in keep:
            kids.setdefault(heads[hid].parent_id, []).append(heads[hid])
        rows = []

        def walk(parent_id, depth):
            for h in sorted(kids.get(parent_id, []), key=_order_key):
                rows.append({"id": h.id, "headName": h.head_name, "path": h.path(), "parentId": h.parent_id,
                             "depth": depth, "status": h.status,
                             "bankIds": None if usable[h.id] is None else sorted(usable[h.id])})
                walk(h.id, depth + 1)
        walk(None, 0)

        return res("Fund head breakdown fetched", {
            "projectCode": project, "heads": rows, "cells": cells, "loans": loans,
            "banks": [{"id": b.id, "label": bank_label(b), "type": b.type} for b in banks],
            "projects": sorted({c["projectCode"] for c in cells if c["projectCode"]}
                               | {r["lender"]["projectCode"] for r in loans}
                               | {r["borrower"]["projectCode"] for r in loans}) if not project else [project],
        }, 200)
    except Exception as e:
        return res(str(e), [], 500)


def get_lenders(args):
    """
    Who could lend to a head: heads with money in the same account
    (?projectCode&headId&bankCashId — without bankCashId every account the head is used in),
    the project's own heads first, then other projects.
    """
    try:
        project_code = (args.get("projectCode") or "").strip()
        borrower = FundHead.query.get(int(args.get("headId") or 0))
        if not project_code or not borrower:
            return res("projectCode and headId required", [], 400)
        accounts = {int(args["bankCashId"])} if args.get("bankCashId") else borrower.bank_ids()
        if args.get("bankCashId") and not borrower.usable_from(args["bankCashId"]):
            return res("Lenders fetched", [], 200)
        heads = {}
        for h in FundHead.query.filter(FundHead.status == "Active").all():
            ids = h.bank_ids()
            if accounts is None or ids is None or (accounts & ids):
                heads[h.id] = h
        labels = {b.id: bank_label(b) for b in BankCash.query.all()}
        names = dict(db.session.query(Project.project_code, Project.project_name).all())
        rows = [{"projectCode": proj, "projectName": names.get(proj), "headId": hid, "path": heads[hid].path(),
                 "available": _f(b["available"]), "isOwnProject": proj == project_code,
                 "bankCashId": bank, "bankCash": labels.get(bank)}
                for (hid, proj, bank), b in account_balances(list(heads)).items()
                if b["available"] > 0 and proj and bank and (accounts is None or bank in accounts)
                and heads[hid].usable_from(bank) and (hid, proj) != (borrower.id, project_code)]
        rows.sort(key=lambda r: (not r["isOwnProject"], r["projectCode"], -r["available"]))
        return res("Lenders fetched", rows, 200)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 5b. PERCENTAGE SPLIT + WHAT A RECEIPT WILL DO
# ══════════════════════════════════════════════════════════════════

def get_percentages(args):
    try:
        project_code, bank_cash_id = (args.get("projectCode") or "").strip(), args.get("bankCashId")
        if not project_code or not bank_cash_id:
            return res("projectCode and bankCashId required", [], 400)
        rows = [{"headId": r.head_id, "path": r.head.path(), "percent": float(r.percent),
                 "usable": r.head.status == "Active" and r.head.usable_from(bank_cash_id)}
                for r in percent_rows(project_code, bank_cash_id)]
        return res("Percentages fetched", {"projectCode": project_code, "bankCashId": int(bank_cash_id), "rows": rows}, 200)
    except Exception as e:
        return res(str(e), [], 500)


def save_percentages(data, user_id):
    """{ projectCode, bankCashId, rows: [{headId, percent}] } — must add up to 100; [] removes the split."""
    try:
        project_code = (data.get("projectCode") or "").strip()
        if not _can_edit_fund_heads(project_code, user_id):
            return res("Only users with edit permission on Fund Heads can set the percentages", [], 403)
        if not Project.query.filter_by(project_code=project_code).first():
            return res("Project not found", [], 404)
        account = BankCash.query.get(int(data.get("bankCashId") or 0))
        if not account:
            return res("Bank / cash account not found", [], 404)
        rows, seen = [], set()
        for r in data.get("rows") or []:
            try:
                hid, pct = int(r.get("headId")), Decimal(str(r.get("percent"))).quantize(Decimal("0.0001"))
            except (TypeError, ValueError, ArithmeticError, AttributeError):
                return res("Each row needs a fund head and a percentage", [], 400)
            h = FundHead.query.get(hid)
            if not h:
                return res("Selected fund head does not exist", [], 404)
            if h.status != "Active" or not h.usable_from(account.id):
                return res(f"Fund head '{h.path()}' is inactive or not usable from this account", [], 400)
            if hid in seen:
                return res(f"'{h.path()}' appears twice", [], 400)
            if not 0 < pct <= 100:
                return res(f"Percentage of '{h.path()}' must be more than 0 and at most 100", [], 400)
            seen.add(hid)
            rows.append((hid, pct))
        total = sum((p for _, p in rows), Decimal("0"))
        if rows and total != HUNDRED:
            return res(f"The percentages add up to {total.normalize():f}% — they must add up to 100%", [], 400)
        FundHeadPercent.query.filter_by(project_code=project_code, bank_cash_id=account.id) \
            .delete(synchronize_session=False)
        for i, (hid, pct) in enumerate(rows, start=1):
            db.session.add(FundHeadPercent(project_code=project_code, bank_cash_id=account.id, head_id=hid,
                                           percent=pct, sl_no=i, updated_by=user_id))
        db.session.commit()
        return res("Percentages saved" if rows else "Percentage split removed",
                   {"rows": [{"headId": h, "percent": float(p)} for h, p in rows]}, 200)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def get_receipt_plan(args):
    """
    What a receipt will do, before it is saved: ?projectCode&bankCashId&amount[&receiptId when editing]
    → loans it repays first, what is left, and the left amount divided by the saved percentages.
    """
    try:
        project_code, bank_cash_id = (args.get("projectCode") or "").strip(), args.get("bankCashId")
        amount = money(args.get("amount"))
        if not project_code or not bank_cash_id:
            return res("projectCode and bankCashId required", [], 400)
        bank_cash_id = int(bank_cash_id)
        if args.get("receiptId"):
            from app.models.saleReceipt import SaleReceiptMaster
            receipt = db.session.get(SaleReceiptMaster, int(args["receiptId"]))
            if not receipt:
                return res("Sale receipt not found", [], 404)
            repayments, skipped = repayments_for_edit(receipt, bank_cash_id, amount)
        else:
            repayments, skipped = plan_repayments(project_code, bank_cash_id, amount)
        paid = sum((p.amount for p in repayments), Decimal("0"))
        rest = max(amount - paid, Decimal("0"))
        path = lambda hid: db.session.get(FundHead, hid).path()
        return res("Receipt plan", {
            "amount": _f(amount), "loanTotal": _f(paid), "rest": _f(rest),
            "repayments": [{"borrowerHeadId": p.borrower[0], "borrowerHead": path(p.borrower[0]),
                            "lenderProjectCode": p.lender[1], "lenderHead": path(p.lender[0]),
                            "isInterProject": p.lender[1] != p.borrower[1], "amount": _f(p.amount)} for p in repayments],
            # owed, but this bank / cash account cannot pay it (heads of another account)
            "notPayableHere": _f(sum((x.outstanding for x in skipped), Decimal("0"))),
            "percents": [{"headId": r.head_id, "path": r.head.path(), "percent": float(r.percent)}
                         for r in percent_rows(project_code, bank_cash_id)],
            "defaultSplit": [{"headId": h, "path": path(h), "amount": _f(a)}
                             for h, a in default_parts(project_code, bank_cash_id, rest)],
        }, 200)
    except (ArithmeticError, ValueError):
        return res("amount must be a number", [], 400)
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
        "bankCashId": a.bank_cash_id, "bankCash": bank_label(a.bank_cash),
        "direction": a.direction, "amount": _f(a.amount), "reason": a.reason, "isOpening": bool(a.is_opening),
        "status": a.status, "reversalReason": a.reversal_reason, "reversedAt": _fmt_date(a.reversed_at),
        "createdBy": a.creator.username if a.creator else None, "createdTs": created_ts(a.created_at),
    }


def create_adjustment(data, user_id):
    """
    { projectCode, headId, direction IN|OUT, amount, reason }  — or
    { projectCode, headId, setAvailable, reason }  sets the head's available
    money to that figure (the difference is posted as IN or OUT).
    bankCashId = the account; needed when the head is used in several accounts.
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
        bank_id = account_for([head], data.get("bankCashId"))

        if data.get("setAvailable") not in (None, ""):
            target = money(data.get("setAvailable"))
            if target < 0:
                return res("Available balance cannot be negative", [], 400)
            now = head_balances([head.id], project_code, bank_id)[head.id]["available"]
            diff = target - now
            if diff == 0:
                return res(f"'{head.path()}' already has {fmt_inr(target)} available here — nothing to adjust", [], 400)
            direction, amount = ("IN", diff) if diff > 0 else ("OUT", -diff)
        else:
            direction = (data.get("direction") or "").upper()
            amount = money(data.get("amount"))
            if direction not in ("IN", "OUT"):
                return res("direction must be IN (add) or OUT (reduce)", [], 400)
            if amount <= 0:
                return res("Amount must be more than zero", [], 400)

        a = FundHeadAdjustment(adjustment_no=_next_adjustment_no(),
                               adjustment_date=parse_entry_date(data.get("adjustmentDate"), "Adjustment date") or today_ist(),
                               head_id=head.id, project_code=project_code, bank_cash_id=bank_id,
                               direction=direction, amount=amount,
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
            q = q.filter(FundHeadAdjustment.bank_cash_id == int(args["bankCashId"]))
        if args.get("projectCode"):
            q = q.filter(FundHeadAdjustment.project_code == args["projectCode"])
        if args.get("status"):
            q = q.filter(FundHeadAdjustment.status == args["status"])
        rows = paginate_query(q.order_by(FundHeadAdjustment.id.desc()))[0]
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
        if st == "sale_receipt":             # its loan repayments stay; only the rest changes heads
            try:
                apply_receipt_parts(doc, {"fundHeadId": data.get("fundHeadId"),
                                          "fundHeadSplit": data.get("fundHeadSplit")}, existing_repayments(doc))
            except FundHeadError as e:
                db.session.rollback()
                return res(str(e), [], 400)
            doc.fund_head = db.session.get(FundHead, doc.fund_head_id) if doc.fund_head_id else None
        elif "fundHeadSplit" in data:        # one head or several (split)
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
        if before == after:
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

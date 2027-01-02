"""
Rules that find financial risks. Plain SQL and arithmetic: no AI, no network.

Each rule gets a Facts object and yields alerts (see _alert). A rule only reads; it never changes a
document. The figures come from the same functions as the report pages wherever one exists.
"""
from collections import defaultdict
from datetime import date, timedelta
from functools import cached_property
from statistics import median

from sqlalchemy import func, or_

from app.extensions import db
from app.models.accounting import AccountingLedger as A, AccountingLedgerLine as L
from app.models.bankCash import BankCash
from app.models.billPaymentReceipt import BillPaymentReceiptMaster as Payment
from app.models.category_group import GroupMaster
from app.models.cc_code import CCCode
from app.models.fundHead import FundHeadTransfer
from app.models.item import Item
from app.models.orderMaster import OrderItem, OrderMaster
from app.models.saleBill import SaleBillMaster
from app.models.stockLedger import StockBatch
from app.models.vendor import Vendor
from app.modules.ai import finance_reports as reports
from app.modules.ai.finance_plan import DAY, add_months, fy_start
from app.modules.ai.finance_reports import rupees
from app.modules.finance.accounting import ledger_service as ledgers
from app.modules.finance.accounting.perpetual_inventory_config import PB_NO_VENDOR_PAYABLE_CATEGORIES
from app.modules.finance.cash_flow.service import terms_days

RECENT = 30     # days: how long ago an order, receipt, payment or bill may be to be looked at
HISTORY = 180   # days before that: what is normal
REFS = 6


class Facts:
    """Data that several rules need, loaded once per run."""

    def __init__(self, today, limits):
        self.today, self.limits = today, limits
        self.projects = reports._project_names()

    def _open_invoices(self, kind):
        ask = reports.Ask({"today": self.today}, None, None, None, None, [], [])
        rows = [r for r in reports._invoices(kind, ask) if r["status"] in ("unpaid", "part") and r["_day"]]
        codes = {v: k for k, v in self.projects.items()}
        terms = {} if kind == "purchase" else {
            i: terms_days(t) for i, t in db.session.query(SaleBillMaster.id, SaleBillMaster.payment_terms)
            .filter(SaleBillMaster.id.in_([r["id"] for r in rows]))}
        for r in rows:
            r["due"] = r["_day"] + timedelta(days=self.limits["credit_days"] if kind == "purchase" else terms.get(r["id"], 0))
            r["late"] = (self.today - r["due"]).days
            r["code"] = r["project"] if r["project"] in self.projects else codes.get(r["project"])
        return rows

    @cached_property
    def to_pay(self):
        return self._open_invoices("purchase")

    @cached_property
    def to_receive(self):
        return self._open_invoices("sale")

    @cached_property
    def banks(self):
        """[(BankCash id, name, type, balance)] of every account with postings."""
        name = func.coalesce(BankCash.bank_name, BankCash.bank_holder_name, BankCash.bank_code)
        signed = db.case((L.dr_cr == "Dr", L.amount), else_=-L.amount)
        return [(i, n, (t or "").upper(), float(v)) for i, n, t, v in db.session.query(BankCash.id, name, BankCash.type, func.sum(signed))
                .join(L, L.bank_cash_id == BankCash.id).join(A, A.id == L.posting_id)
                .filter(L.account_type == "BankCash", *_live(), A.posting_date <= self.today).group_by(BankCash.id)]

    @cached_property
    def profit(self):
        """{project: {"year", "recent", "before": (income, expense)}}: this year; the last 3 full months; the 3 before."""
        month = self.today.replace(day=1)
        spans = {"year": (fy_start(self.today), self.today), "recent": (add_months(month, -3), month - DAY),
                 "before": (add_months(month, -6), add_months(month, -3) - DAY)}
        active = [c for c, in db.session.query(A.project_code).filter(A.project_code.isnot(None), A.posting_date >= min(s[0] for s in spans.values()))
                  .distinct().order_by(A.project_code)]
        out = {}
        for code in active:
            out[code] = {}
            for name, (first, last) in spans.items():
                p = reports._pl([code], first, last)
                out[code][name] = (round(p["income"], 2), round(p["expense"], 2))
        return out

    @cached_property
    def loans(self):
        """[{lender, borrower, outstanding, since, refs}] between projects, the oldest unpaid first."""
        from app.modules.finance.fund_head.service import _loan_pairs
        by_pair = defaultdict(list)
        for t in FundHeadTransfer.query.filter_by(workflow_status="Approved", transfer_type="LOAN").order_by(FundHeadTransfer.transfer_date):
            by_pair[(t.from_head_id, t.project_code, t.bank_cash_id), (t.to_head_id, t.to_project_code, t.bank_cash_id)].append(t)
        out = {}
        for pair, p in _loan_pairs().items():
            (_, lender, _), (_, borrower, _) = pair
            left = p["lent"] - p["repaid"]
            if left <= 0 or lender == borrower:
                continue
            repaid, open_ones = p["repaid"], []
            for t in by_pair[pair]:          # repayments settle the oldest loan first
                if repaid >= t.amount:
                    repaid -= t.amount
                else:
                    repaid = 0
                    open_ones.append(t)
            row = out.setdefault((lender, borrower), {"lender": lender, "borrower": borrower, "outstanding": 0.0, "since": None, "refs": []})
            row["outstanding"] += float(left)
            for t in open_ones:
                row["since"] = min(filter(None, (row["since"], t.transfer_date)))
                row["refs"].append({"docType": "FUND_TRANSFER", "docId": t.id, "no": t.transfer_no, "date": t.transfer_date.isoformat(), "amount": float(t.amount)})
        return sorted(out.values(), key=lambda r: r["since"] or self.today)


def _live():
    return A.is_reversal.is_(False), A.is_reversed.is_(False)


def _alert(key, severity, title, reason, amount, confidence, project=None, refs=(), event=None, action=None):
    """event: the day it happened. Such an alert stays until somebody closes it, also when it gets older."""
    return {"key": str(key)[:160], "severity": severity, "title": title[:300], "reason": reason, "action": action, "amount": round(float(amount), 2),
            "confidence": confidence, "project_code": project, "refs": list(refs)[:REFS], "event_date": event}


def _invoice_ref(r):
    return {"docType": r["docType"], "docId": r["docId"], "no": r["no"], "date": r["date"], "amount": r["amount"]}


def _days(n):
    return f"{n} day" + ("" if n == 1 else "s")


# ── purchase prices and stock cost ───────────────────────────────

def price_rise(f):
    """Rate of an approved order against the average rate of the same item before it."""
    O, I, lim = OrderMaster, OrderItem, f.limits
    lines = (db.session.query(I.id, I.item_code, I.qty, I.rate, O.id, O.order_no, O.order_date, O.project_code, Vendor.ledger_name, Item.item_name)
             .join(O, O.id == I.order_id).outerjoin(Vendor, Vendor.id == O.vendor_id).outerjoin(Item, Item.item_code == I.item_code)
             .filter(O.workflow_status == "Approved", func.coalesce(O.status, "Active") == "Active", O.transfer_project_site.is_(None),
                     O.category_code.notin_(PB_NO_VENDOR_PAYABLE_CATEGORIES), O.sub_code.notin_(PB_NO_VENDOR_PAYABLE_CATEGORIES),
                     O.order_date >= f.today - timedelta(days=RECENT + HISTORY), O.order_date <= f.today,
                     I.item_code.isnot(None), I.rate > 0, I.qty > 0).order_by(O.order_date, O.id, I.id))
    seen = defaultdict(list)
    for line_id, code, qty, rate, order_id, no, day, project, vendor, name in lines:
        qty, rate = float(qty), float(rate)
        earlier = [x for x in seen[code] if x["order"] != order_id and (day - x["day"]).days <= HISTORY]
        if earlier and day >= f.today - timedelta(days=RECENT):
            normal = sum(x["qty"] * x["rate"] for x in earlier) / sum(x["qty"] for x in earlier)
            rise, extra = (rate / normal - 1) * 100, (rate - normal) * qty
            if rise >= lim["price_rise_percent"] and extra >= lim["price_min_extra"]:
                last = earlier[-1]
                sure = len({x["order"] for x in earlier}) > 1
                critical = rise >= lim["price_critical_percent"] and sure
                yield _alert(
                    line_id, "critical" if critical else "high", f"{name or code}: price up by {rise:.0f}%",
                    f"Order {no} from {vendor or 'an unnamed vendor'} has the rate {rupees2(rate)}. The average of {len(earlier)} earlier purchase(s) "
                    f"is {rupees2(normal)}, and the last one was {rupees2(last['rate'])} from {last['vendor'] or 'an unnamed vendor'}. "
                    f"This order costs {rupees(extra)} more than normal.",
                    extra, 90 if sure else 65, project, event=day, action="Ask the vendor for the reason and compare with another quotation before the next order.",
                    refs=[{"docType": "ORDER", "docId": order_id, "no": no, "date": day.isoformat(), "amount": round(qty * rate, 2)},
                          *({"docType": "ORDER", "docId": x["order"], "no": x["no"], "date": x["day"].isoformat(), "amount": round(x["qty"] * x["rate"], 2)}
                            for x in earlier[::-1][:3])])
        seen[code].append({"order": order_id, "no": no, "day": day, "qty": qty, "rate": rate, "vendor": vendor})


def rupees2(v):
    return f"{rupees(int(v))}.{round(v * 100) % 100:02d}" if v < 100000 else rupees(v)


def stock_cost(f):
    """Average cost of stock received lately against the 6 months before, up or down."""
    B, lim = StockBatch, f.limits
    start = f.today - timedelta(days=RECENT)
    new = B.receipt_date > start
    rows = (db.session.query(B.item_code, func.max(Item.item_name),
                             func.sum(db.case((new, B.amount), else_=0)), func.sum(db.case((new, B.qty_received), else_=0)),
                             func.sum(db.case((new, 0), else_=B.amount)), func.sum(db.case((new, 0), else_=B.qty_received)), func.max(B.receipt_date))
            .outerjoin(Item, Item.item_code == B.item_code)
            .filter(B.is_reversed.is_(False), B.qty_received > 0, B.item_code.isnot(None), B.receipt_date > start - timedelta(days=HISTORY),
                    B.receipt_date <= f.today, B.rate > 0).group_by(B.item_code))
    for code, name, new_amount, new_qty, old_amount, old_qty, last in rows:
        if not new_qty or not old_qty:
            continue
        cost, normal = float(new_amount) / float(new_qty), float(old_amount) / float(old_qty)
        change, effect = (cost / normal - 1) * 100, abs(cost - normal) * float(new_qty)
        if abs(change) < lim["stock_change_percent"] or effect < lim["stock_min_amount"]:
            continue
        grns = (db.session.query(B.grn_id, func.min(B.batch_no), func.max(B.receipt_date), func.sum(B.amount))
                .filter(B.item_code == code, B.is_reversed.is_(False), B.receipt_date > start, B.grn_id.isnot(None))
                .group_by(B.grn_id).order_by(func.sum(B.amount).desc()).limit(REFS))
        yield _alert(
            code, "high" if change > 0 else "medium", f"{name or code}: stock cost {'up' if change > 0 else 'down'} by {abs(change):.0f}%",
            f"Stock received in the last {RECENT} days costs {rupees2(cost)} per unit on average. In the 6 months before it was {rupees2(normal)}. "
            f"The effect is {rupees(effect)}.", effect, 80,
            refs=[{"docType": "GRN", "docId": g, "no": no, "date": d.isoformat(), "amount": float(a)} for g, no, d, a in grns],
            action="Check the rate and unit on these receipts. A wrong unit or rate is the most common reason.")


# ── cash and dues ────────────────────────────────────────────────

def cash_shortage(f):
    days = f.limits["cash_days"]
    if not f.banks:
        return
    bank = sum(b[3] for b in f.banks)
    due = sorted((r for r in f.to_pay if r["late"] >= -days), key=lambda r: -r["amount"])
    total = sum(r["amount"] for r in due)
    late = sum(r["amount"] for r in due if r["late"] > 0)
    coming = sum(r["amount"] for r in f.to_receive if 0 >= r["late"] >= -days)
    if total > max(bank, 0) and total:
        gap = total - bank
        yield _alert(
            "company", "critical", f"Not enough money for the next {days} days: short by {rupees(gap)}",
            f"Bank and cash have {rupees(bank)} in the ledger. Vendor bills of {rupees(total)} are due within {days} days, {rupees(late)} of it is already late. "
            f"Customer invoices of {rupees(coming)} fall due in the same days, if they pay on time.", gap, 75,
            refs=map(_invoice_ref, due), action="Collect the oldest customer invoices first and pay vendors in the order of the payment list.")
    elif total and bank < total * 1.25:
        yield _alert(
            "company", "medium", f"Money is tight for the next {days} days",
            f"Bank and cash have {rupees(bank)} and vendor bills of {rupees(total)} are due. Only {rupees(bank - total)} is left after paying them.",
            total, 75, refs=map(_invoice_ref, due), action="Delay payments that are not due yet.")
    for i, name, kind, balance in f.banks:
        if balance < -1:
            cash = kind == "CASH"
            yield _alert(
                f"balance-{i}", "critical" if cash else "high", f"{name}: balance is below zero ({rupees(balance)})",
                "A cash account cannot be below zero, so an entry is missing or wrong." if cash else
                "The ledger shows more paid than received. It is an overdraft, or a receipt is not entered yet.", -balance, 95 if cash else 70,
                action="Match this account with the cash book or bank statement.")


def _overdue(f, rows, sale):
    lim = f.limits
    groups = defaultdict(list)
    for r in rows:
        if r["late"] > 0:
            groups[r["code"], r["partyId"], r["party"]].append(r)
    for (code, party_id, party), late in groups.items():
        total, oldest = sum(r["amount"] for r in late), max(r["late"] for r in late)
        if total < lim["overdue_min"] or oldest <= lim["overdue_high_days"]:
            continue
        late.sort(key=lambda r: -r["late"])
        critical = total >= lim["overdue_critical_amount"] and oldest > 2 * lim["overdue_high_days"]
        project = f.projects.get(code) or code
        if sale:
            title, action = f"{party or 'Customer'} owes {rupees(total)}, late by {_days(oldest)}", "Call the customer, and check that no bill is under dispute."
            basis = "The due date comes from the payment terms on each invoice."
        else:
            title = f"Payment of {rupees(total)} to {party or 'a vendor'} is late by {_days(oldest)}"
            action, basis = "Pay the oldest bill first, or agree a date with the vendor.", f"A bill counts as due {lim['credit_days']} days after its date."
        yield _alert(f"{code}:{party_id}", "critical" if critical else "high", title,
                     f"{len(late)} invoice(s) of {project} are past their due date. {basis}", total, 85 if sale else 75, code,
                     refs=map(_invoice_ref, late), action=action)


def overdue_payments(f):
    yield from _overdue(f, f.to_pay, sale=False)


def overdue_collections(f):
    yield from _overdue(f, f.to_receive, sale=True)


# ── unusual entries ──────────────────────────────────────────────

def double_payments(f):
    P, lim = Payment, f.limits
    start = f.today - timedelta(days=RECENT)
    rows = (db.session.query(P, Vendor.ledger_name).outerjoin(Vendor, Vendor.id == P.vendor_id)
            .filter(P.workflow_status == "Approved", func.coalesce(P.status, "Active") == "Active", P.vendor_id.isnot(None), P.total_invoice_amount > 0,
                    P.payment_date >= start - timedelta(days=lim["duplicate_days"]), P.payment_date <= f.today).order_by(P.payment_date, P.id).all())
    groups = defaultdict(list)
    for p, vendor in rows:
        for q in groups[p.vendor_id, p.total_invoice_amount]:
            same_utr = bool((p.utr_voucher_no or "").strip()) and (p.utr_voucher_no or "").strip().upper() == (q.utr_voucher_no or "").strip().upper()
            same_bill = p.purchase_bill_id is not None and p.purchase_bill_id == q.purchase_bill_id
            other_bills = p.purchase_bill_id and q.purchase_bill_id and not same_bill
            if p.payment_date < start or (p.payment_date - q.payment_date).days > lim["duplicate_days"] or (other_bills and not same_utr):
                continue
            sure = same_utr or same_bill
            why = "They have the same UTR number." if same_utr else "Both are for the same purchase bill." if same_bill else "They have the same vendor and amount."
            yield _alert(f"{q.id}-{p.id}", "critical" if sure else "high", f"{vendor}: {rupees(p.total_invoice_amount)} may be paid twice",
                         f"Payments {q.receipt_no} and {p.receipt_no} are {_days((p.payment_date - q.payment_date).days)} apart. {why}",
                         p.total_invoice_amount, 90 if sure else 60, p.project_code, event=p.payment_date,
                         refs=[{"docType": "BILL_PAYMENT", "docId": x.id, "no": x.receipt_no, "date": x.payment_date.isoformat(), "amount": float(x.total_invoice_amount)}
                               for x in (q, p)], action="Check both in the bank statement. If it was paid twice, ask the vendor to return it or adjust it.")
            break
        groups[p.vendor_id, p.total_invoice_amount].append(p)


def large_payments(f):
    P, lim = Payment, f.limits
    start = f.today - timedelta(days=RECENT)
    rows = (db.session.query(P.id, P.receipt_no, P.payment_date, P.project_code, P.vendor_id, Vendor.ledger_name, P.total_invoice_amount)
            .join(Vendor, Vendor.id == P.vendor_id)
            .filter(P.workflow_status == "Approved", func.coalesce(P.status, "Active") == "Active", P.total_invoice_amount > 0,
                    P.payment_date >= start - timedelta(days=365), P.payment_date <= f.today).order_by(P.payment_date, P.id))
    past = defaultdict(list)
    for i, no, day, project, vendor_id, vendor, amount in rows:
        amount, before = float(amount), past[vendor_id]
        if day >= start and len(before) >= 4 and amount >= lim["payment_min"] and amount >= lim["payment_times"] * median(before):
            normal = median(before)
            yield _alert(i, "high", f"{vendor}: payment of {rupees(amount)} is unusually large",
                         f"Payment {no} is {amount / normal:.0f} times the usual {rupees(normal)} for this vendor ({len(before)} earlier payments).",
                         amount, 60, project, event=day, refs=[{"docType": "BILL_PAYMENT", "docId": i, "no": no, "date": day.isoformat(), "amount": amount}],
                         action="Check the bill behind this payment.")
        before.append(amount)


def duplicate_bills(f):
    for reason, bills in reports.duplicate_groups():
        latest = max(bills, key=lambda b: b["date"])
        day = date.fromisoformat(latest["date"])
        if day < f.today - timedelta(days=90):
            continue
        extra = sum(sorted(b["amount"] for b in bills)[:-1])
        same_no = reason == "Same bill number"
        codes = {b["code"] for b in bills}
        yield _alert("-".join(str(b["docId"]) for b in bills),
                     ("critical" if extra >= f.limits["overdue_critical_amount"] else "high") if same_no else "medium",
                     f"{latest['party']}: a bill may be entered twice ({rupees(extra)})",
                     f"{len(bills)} purchase bills have the {reason.lower()}" + (f" ({latest['billNo']})." if same_no else "."),
                     extra, 85 if same_no else 50, codes.pop() if len(codes) == 1 else None, event=day,
                     refs=[{k: b[k] for k in ("docType", "docId", "no", "date", "amount")} for b in bills],
                     action="Open the bills and compare them before paying.")


def unusual_expenses(f):
    """Spending on an account in a month against its average of the 6 months before."""
    lim, month = f.limits, f.today.replace(day=1)
    groups = {g.id: g for g in GroupMaster.query.filter(GroupMaster.head_under == "Profit & Loss")}
    accounts = {c.id: c for c in CCCode.query.filter(or_(CCCode.group_id.in_(list(groups)), CCCode.pl_linked.is_(True)))
                if not ledgers._pl_is_income(groups.get(c.pl_group_id if c.pl_linked and c.pl_group_id else c.group_id))}
    if not accounts:
        return
    key = func.to_char(A.posting_date, db.literal("YYYY-MM", literal_execute=True))
    spent = defaultdict(dict)
    for project, cc, ym, amount in (db.session.query(A.project_code, L.cc_id, key, func.sum(db.case((L.dr_cr == "Dr", L.amount), else_=-L.amount)))
                                    .join(A, A.id == L.posting_id)
                                    .filter(L.account_type == "CC", L.cc_id.in_(list(accounts)), *_live(), A.posting_date >= add_months(month, -7),
                                            A.posting_date <= f.today).group_by(A.project_code, L.cc_id, key)):
        spent[project, cc][ym] = float(amount)
    for (project, cc), months in spent.items():
        for start in (add_months(month, -1), month):
            now = months.get(f"{start:%Y-%m}", 0)
            before = [v for v in (months.get(f"{add_months(start, -n):%Y-%m}", 0) for n in range(1, 7)) if v > 0]
            if len(before) < 3:
                continue
            normal = sum(before) / len(before)
            if now < lim["expense_times"] * normal or now - normal < lim["expense_min_extra"]:
                continue
            last = min(add_months(start, 1) - DAY, f.today)
            lines = (db.session.query(A.source_type, A.source_id, A.voucher_no, A.posting_date, func.sum(L.amount)).join(A, A.id == L.posting_id)
                     .filter(L.cc_id == cc, L.account_type == "CC", L.dr_cr == "Dr", *_live(), A.project_code == project,
                             A.posting_date >= start, A.posting_date <= last)
                     .group_by(A.id).order_by(func.sum(L.amount).desc()).limit(REFS))
            times = now / normal
            yield _alert(f"{project}:{cc}:{start:%Y-%m}", "high" if times >= 1.5 * lim["expense_times"] else "medium",
                         f"{accounts[cc].cc_name}: {rupees(now)} in {start:%B %Y}, {times:.1f} times the normal",
                         f"The average of the months before is {rupees(normal)} for {f.projects.get(project) or project or 'no project'}. "
                         f"This month is {rupees(now - normal)} more.", now - normal, 70, project, event=last,
                         refs=[{"docType": reports.SOURCE_DOC_TYPES.get(s), "docId": i, "no": no, "date": d.isoformat(), "amount": float(a)}
                               for s, i, no, d, a in lines], action="Open the largest entries and check that they are on the right account and month.")


# ── profit, loans, books ─────────────────────────────────────────

def project_losses(f):
    lim = f.limits
    for code, p in f.profit.items():
        name = f.projects.get(code) or code
        income, expense = p["year"]
        loss = expense - income
        if income > 0 and loss >= lim["loss_min"]:
            yield _alert(f"loss:{code}:{fy_start(f.today).year}", "critical" if loss >= lim["loss_critical_amount"] else "high",
                         f"{name} is in loss by {rupees(loss)} this financial year",
                         f"Income is {rupees(income)} and expense is {rupees(expense)}. Work that is done but not billed yet is not in the income.",
                         loss, 75, code, action="Check unbilled work first, then the largest expense accounts of this project.")
        (i1, e1), (i0, e0) = p["recent"], p["before"]
        if i1 > lim["loss_min"] and i0 > lim["loss_min"]:
            now, before = (i1 - e1) / i1 * 100, (i0 - e0) / i0 * 100
            if before - now >= lim["margin_drop_points"]:
                yield _alert(f"margin:{code}:{f.today:%Y-%m}", "high", f"{name}: profit margin fell from {before:.0f}% to {now:.0f}%",
                             f"In the last 3 full months income was {rupees(i1)} and expense {rupees(e1)}. In the 3 months before, {rupees(i0)} and {rupees(e0)}.",
                             (before - now) / 100 * i1, 70, code, event=f.today.replace(day=1) - DAY,
                             action="Compare the expense accounts of both periods to find what grew faster than the income.")


def old_loans(f):
    for loan in f.loans:
        age = (f.today - loan["since"]).days if loan["since"] else 0
        if age <= f.limits["loan_days"]:
            continue
        lender, borrower = (f.projects.get(loan[k]) or loan[k] for k in ("lender", "borrower"))
        yield _alert(f"{loan['lender']}:{loan['borrower']}", "medium", f"{borrower} still owes {rupees(loan['outstanding'])} to {lender}",
                     f"The oldest unpaid part is from {loan['since']:%d-%m-%Y}, {_days(age)} ago.", loan["outstanding"], 90, loan["borrower"],
                     refs=loan["refs"], action="Repay the oldest part from the next customer receipt of this project.")


def book_errors(f):
    from app.modules.finance.accounting.audit_service import get_posting_audit
    for c in reports._data(get_posting_audit({}))["checks"]:
        if c["status"] != "error" or c["key"] not in ("tb_balanced", "unposted", "orphans"):
            continue
        value = c["value"] if isinstance(c["value"], (int, float)) else c["detailCount"]
        balance = c["key"] == "tb_balanced"
        yield _alert(c["key"], "critical" if balance else "high",
                     f"Books: debit and credit differ by {rupees(value)}" if balance else f"Books: {c['title'].lower()} ({value:g})",
                     c["hint"] or c["title"], abs(value) if balance else 0, 95,
                     refs=[{"docType": reports.SOURCE_DOC_TYPES.get(d.get("source_type")), "docId": None, "no": d["voucher_no"], "date": None, "amount": None}
                           for d in c["detail"] if d.get("voucher_no")], action="Open Accounting Health to see and correct them.")


def ai_spending(f):
    """The AI budget of the month (Settings > AI Usage)."""
    from app.modules.ai import usage
    b = usage.budget_state()
    if b["level"]:
        full = b["level"] == 2
        yield _alert(f"{f.today:%Y-%m}", "critical" if full else "high",
                     f"AI budget of this month is used up ({rupees(b['spent'])})" if full else f"{b['percent']:g}% of this month's AI budget is used",
                     f"{rupees(b['spent'])} of {rupees(b['budget'])}." + (" Documents and questions are not sent to the AI until next month." if full else ""),
                     b["spent"], 99, action="See who and what used it under Settings > AI Usage, or change the budget there.")


RULES = {
    "price_rise": price_rise, "stock_cost": stock_cost, "cash_shortage": cash_shortage, "overdue_payments": overdue_payments,
    "overdue_collections": overdue_collections, "double_payments": double_payments, "large_payments": large_payments,
    "duplicate_bills": duplicate_bills, "unusual_expenses": unusual_expenses, "project_losses": project_losses,
    "old_loans": old_loans, "book_errors": book_errors, "ai_spending": ai_spending,
}


# ── the lists behind the advisor page ────────────────────────────

def payment_order(f):
    """Open vendor invoices, the most urgent first: how late (60 points), how much (25), vendor still supplying (15)."""
    buying = {v for v, in db.session.query(OrderMaster.vendor_id).filter(OrderMaster.workflow_status == "Approved",
              OrderMaster.order_date >= f.today - timedelta(days=60), OrderMaster.vendor_id.isnot(None)).distinct()}
    biggest = max((r["amount"] for r in f.to_pay), default=0) or 1
    rows = []
    for r in f.to_pay:
        active = r["partyId"] in buying
        score = min(max(r["late"], 0), 90) / 90 * 60 + r["amount"] / biggest * 25 + 15 * active
        why = [f"late by {_days(r['late'])}" if r["late"] > 0 else f"due in {_days(-r['late'])}" if r["late"] else "due today"]
        if active:
            why.append("still supplying us")
        rows.append({**_line(r), "score": round(score), "why": ", ".join(why)})
    return _top(rows)


def collection_order(f):
    biggest = max((r["amount"] for r in f.to_receive), default=0) or 1
    return _top([{**_line(r), "score": round(min(max(r["late"], 0), 90) / 90 * 60 + r["amount"] / biggest * 40),
                  "why": f"late by {_days(r['late'])}" if r["late"] > 0 else f"due in {_days(-r['late'])}" if r["late"] else "due today"} for r in f.to_receive])


def _line(r):
    return {"docType": r["docType"], "docId": r["docId"], "no": r["no"], "party": r["party"], "project": r["project"], "code": r["code"],
            "amount": r["amount"], "due": r["due"].isoformat(), "late": r["late"]}


def _top(rows, each=30):
    """The first rows of every project: a user of one project must find its rows too."""
    rows.sort(key=lambda r: -r["score"])
    count, out = defaultdict(int), []
    for r in rows:
        count[r["code"]] += 1
        if count[r["code"]] <= each:
            out.append(r)
    return out


def summary(f):
    """Everything the page shows apart from alerts. Rows carry the project code, to be filtered for each user."""
    days = f.limits["cash_days"]
    totals = defaultdict(lambda: dict.fromkeys(("toPay", "late", "dueSoon", "toReceive", "lateReceive"), 0.0))
    for r in f.to_pay:
        t = totals[r["code"]]
        t["toPay"] += r["amount"]
        t["late"] += r["amount"] if r["late"] > 0 else 0
        t["dueSoon"] += r["amount"] if r["late"] >= -days else 0
    for r in f.to_receive:
        t = totals[r["code"]]
        t["toReceive"] += r["amount"]
        t["lateReceive"] += r["amount"] if r["late"] > 0 else 0
    margins = []
    for code, p in f.profit.items():
        income, expense = p["year"]
        margins.append({"code": code, "project": f.projects.get(code) or code, "income": income, "expense": expense, "profit": round(income - expense, 2),
                        "margin": round((income - expense) / income * 100, 1) if income > 0 else None,
                        **{k: round((i - e) / i * 100, 1) if i > 0 else None for k, (i, e) in (("recent", p["recent"]), ("before", p["before"]))}})
    return {"today": f.today.isoformat(), "cashDays": days, "bank": round(sum(b[3] for b in f.banks), 2),
            "banks": [{"name": n, "balance": round(v, 2)} for _, n, _, v in f.banks],
            "totals": [{"code": c, **{k: round(v, 2) for k, v in t.items()}} for c, t in totals.items()],
            "payments": payment_order(f), "collections": collection_order(f), "margins": sorted(margins, key=lambda m: m["profit"]),
            "loans": [{"code": r["borrower"], "lenderCode": r["lender"], "borrower": f.projects.get(r["borrower"]) or r["borrower"],
                       "lender": f.projects.get(r["lender"]) or r["lender"], "amount": round(r["outstanding"], 2),
                       "since": r["since"].isoformat() if r["since"] else None, "days": (f.today - r["since"]).days if r["since"] else None}
                      for r in f.loans]}

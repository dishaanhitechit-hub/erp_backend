"""Actual figures the ERP fills in by itself, for a financial year up to today.

Only Approved, active documents count and proforma invoices are left out — the same rule
as the Profit & Loss analysis. A figure that can't be worked out yet is None, not 0.
"""
from datetime import date
from decimal import Decimal

from sqlalchemy import func

from app.extensions import db
from app.models.ogSaleOrder import OgSaleOrderMaster
from app.models.pettyCashDocketVoucher import PettyCashDocketVoucher
from app.models.purchaseBill import PurchaseBillMaster
from app.models.saleBill import SaleBillMaster
from app.models.saleReceipt import SaleReceiptMaster
from app.models.saleReceiptBilling import SaleReceiptBillingMaster
from app.models.recruitment import today_ist

# key: (label, unit, lower is better, what it counts)
METRICS = {
    "billing": ("Customer billing", "₹", False, "Approved sale invoices, without GST"),
    "collection": ("Money collected", "₹", False, "Approved sale receipts, by receipt date"),
    "collection_pct": ("Collection %", "%", False, "Received so far ÷ billed (with GST), for this year's invoices"),
    "orders": ("New orders won", "₹", False, "Approved sale orders, without GST, by order date"),
    "net_profit": ("Net profit", "₹", False, "Profit & Loss report"),
    "profit_pct": ("Net profit %", "%", False, "Net profit ÷ income, Profit & Loss report"),
    "receivables": ("Customer dues pending", "₹", True, "Outstanding Receivables report, as of today"),
    "purchases": ("Purchase bills", "₹", True, "Approved purchase bills, without GST"),
    "petty_cash": ("Petty cash spent", "₹", True, "Approved expense dockets"),
}


# nothing booked at all means "no figure", not a perfect saving
SPENDING = ("purchases", "petty_cash")


def fy_bounds(fy):
    y = int(fy[:4])
    return date(y, 4, 1), date(y + 1, 3, 31)


def _sum(column, day, model, start, end, projects, *extra):
    q = db.session.query(func.coalesce(func.sum(column), 0)).filter(
        day.between(start, end), model.workflow_status == "Approved",
        func.coalesce(model.status, "Active") == "Active", *extra)
    if projects:
        q = q.filter(model.project_code.in_(projects))
    return Decimal(str(q.scalar() or 0))


def _profit(start, end, projects):
    from app.modules.finance.accounting.ledger_service import get_profit_loss
    income = expense = Decimal(0)
    for p in projects or [None]:
        d = get_profit_loss({"from_date": str(start), "to_date": str(end), "project_code": p})[0]["data"]
        income += Decimal(str(d["totalIncome"]))
        expense += Decimal(str(d["totalExpense"]))
    return income, income - expense


def _collection_pct(start, end, projects):
    bills = db.session.query(SaleBillMaster.project_code, SaleBillMaster.sale_bill_no, SaleBillMaster.total_invoice_amount).filter(
        SaleBillMaster.invoice_date.between(start, end), SaleBillMaster.workflow_status == "Approved",
        func.coalesce(SaleBillMaster.status, "Active") == "Active", ~SaleBillMaster.mode.ilike("%proforma%"))
    if projects:
        bills = bills.filter(SaleBillMaster.project_code.in_(projects))
    bills = bills.all()
    billed = sum((Decimal(str(b.total_invoice_amount or 0)) for b in bills), Decimal(0))
    if billed <= 0:
        return None
    from app.modules.finance.cash_flow.service import _received_map
    got = _received_map([{"billNo": b.sale_bill_no} for b in bills])
    received = sum((got.get(key, Decimal(0)) for key in {(b.project_code, b.sale_bill_no) for b in bills}), Decimal(0))
    return received / billed * 100


def _compute(key, start, end, projects):
    if key == "billing":
        return _sum(SaleBillMaster.basic_amount, SaleBillMaster.invoice_date, SaleBillMaster, start, end, projects,
                    ~SaleBillMaster.mode.ilike("%proforma%"))
    if key == "purchases":
        return _sum(PurchaseBillMaster.basic_amount, PurchaseBillMaster.processing_date, PurchaseBillMaster, start, end,
                    projects, ~PurchaseBillMaster.mode.ilike("%proforma%"))
    if key == "orders":
        return _sum(OgSaleOrderMaster.basic_amount, OgSaleOrderMaster.og_sale_order_date, OgSaleOrderMaster, start, end, projects)
    if key == "petty_cash":
        return _sum(PettyCashDocketVoucher.total_amount, PettyCashDocketVoucher.voucher_date, PettyCashDocketVoucher,
                    start, end, projects)
    if key == "collection":
        return _sum(SaleReceiptBillingMaster.total_invoice_amount, SaleReceiptMaster.entry_date, SaleReceiptBillingMaster,
                    start, end, projects, SaleReceiptMaster.id == SaleReceiptBillingMaster.receipt_id)
    if key == "collection_pct":
        return _collection_pct(start, end, projects)
    if key == "receivables":
        from app.modules.finance.accounting.ledger_service import get_outstanding_receivables
        return sum((Decimal(str(get_outstanding_receivables({"as_of_date": str(end), "project_code": p})[0]["data"]["total"]))
                    for p in projects or [None]), Decimal(0))
    income, profit = _profit(start, end, projects)
    if key == "net_profit":
        return profit
    return profit / income * 100 if income > 0 else None    # profit_pct


class Figures:
    """Works out each figure once per request, however many employees share it."""

    def __init__(self):
        self.done = {}

    def get(self, key, fy, projects):
        start, end = fy_bounds(fy)
        end = min(end, today_ist())
        if key not in METRICS or end < start:
            return None
        k = (key, fy, tuple(sorted(projects)))
        if k not in self.done:
            value = _compute(key, start, end, sorted(projects))
            if key in SPENDING and not value:
                value = None
            self.done[k] = None if value is None else value.quantize(Decimal("0.01"))
        return self.done[k]

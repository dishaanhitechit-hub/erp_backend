"""
Ask Finance, step 1: what can be asked (REPORTS), the instruction for the AI, and the check of the
filter ("plan") it sends back. Nothing here reads the finance tables.
"""
from datetime import date, datetime, timedelta

MAX_ROWS = 100
DEFAULT_ROWS = 20

BY = ("by_month", "by_party", "by_project", "by_status")
DOC_FILTERS = ("party", "doc_no", "status", "amount")


def _doc(title, types, about, party=True):
    return {"title": title, "types": types, "about": about,
            "filters": DOC_FILTERS if party else DOC_FILTERS[1:],
            "views": ("list", "total", "compare", *(v for v in BY if party or v != "by_party"))}


# types: document reports, run in finance_ask.py (page rights come from the document types).
# pages: everything else, run in finance_reports.py / finance_ask.py; any one of the pages gives access.
# filters: what can narrow the report; a question that needs another one is refused, not half answered.
REPORTS = {
    "sales_invoices": _doc("Sales invoices", ("SALE_BILL",), "sale / billing to customers"),
    "proforma_invoices": _doc("Proforma invoices", ("SALE_BILL",), "proforma sales invoices"),
    "purchase_bills": _doc("Purchase bills", ("PURCHASE_BILL",), "purchases, vendor bills"),
    "payments": _doc("Payments made", ("BILL_PAYMENT", "PAYMENT_VOUCHER"), "money paid out to vendors"),
    "receipts": _doc("Receipts from customers", ("SALE_RECEIPT_BILLING",), "money received from customers"),
    "debit_notes": _doc("Debit notes", ("DEBIT_NOTE",), "debit notes"),
    "credit_notes": _doc("Credit notes", ("CREDIT_NOTE",), "credit notes"),
    "journals": _doc("Journal entries", ("JOURNAL",), "journal vouchers", party=False),
    "contra_entries": _doc("Contra entries", ("CONTRA_ENTRY",), "transfers between own bank / cash accounts", party=False),
    "petty_cash": _doc("Petty cash dockets", ("PETTY_CASH_VOUCHER",), "petty cash or expense dockets", party=False),

    "payables": {
        "title": "Outstanding payables (we have to pay)", "pages": ("accounting_outstanding_payables",),
        "filters": ("party", "amount"), "views": ("list", "total"),
        "about": "ledger balance we owe to each party, without invoices"},
    "receivables": {
        "title": "Outstanding receivables (we will get)", "pages": ("accounting_outstanding_receivables",),
        "filters": ("party", "amount"), "views": ("list", "total"),
        "about": "ledger balance each party owes us, without invoices"},
    "bank_balances": {
        "title": "Bank and cash balances", "pages": ("accounting_bank_ledger",),
        "filters": ("amount",), "views": ("list", "total"), "about": "money in bank or cash now"},

    "unpaid_purchases": {
        "title": "Purchase invoices still to pay", "pages": ("purchases",),
        "filters": ("party", "amount", "older_than_days"), "views": ("list", "total", "by_party", "by_project", "by_age"),
        "about": "which vendor invoices are unpaid, part paid, overdue, how old, ageing"},
    "unpaid_sales": {
        "title": "Sales invoices still to receive", "pages": ("sale",),
        "filters": ("party", "amount", "older_than_days"), "views": ("list", "total", "by_party", "by_project", "by_age"),
        "about": "which customer invoices are not received, part received, overdue, how old, ageing"},
    "party_position": {
        "title": "Full position of a party", "pages": ("purchases", "sale"),
        "filters": ("party",), "views": ("list", "total"),
        "about": "everything about ONE vendor or customer: billed, paid, adjusted, still open, ledger balance"},
    "reconcile_vendors": {
        "title": "Vendor reconciliation: invoices against ledger", "pages": ("purchases",),
        "filters": ("party", "amount"), "views": ("list", "total"),
        "about": "reconcile / match vendor invoices with the accounts, find differences"},
    "reconcile_customers": {
        "title": "Customer reconciliation: invoices against ledger", "pages": ("sale",),
        "filters": ("party", "amount"), "views": ("list", "total"),
        "about": "reconcile / match customer invoices with the accounts, find differences"},
    "gst_reconcile_purchases": {
        "title": "GST reconciliation: purchase bills against ledger", "pages": ("accounting_gst_summary", "purchases"),
        "filters": ("party", "amount"), "views": ("list", "total", "by_party", "by_month", "by_project"),
        "about": "reconcile / match / check GST of purchase bills, input credit (ITC) bill by bill, GST of vendor bills"},
    "gst_reconcile_sales": {
        "title": "GST reconciliation: sales invoices against ledger", "pages": ("accounting_gst_summary", "gstr_1", "sale"),
        "filters": ("party", "amount"), "views": ("list", "total", "by_party", "by_month", "by_project"),
        "about": "reconcile / match / check GST of sales invoices, output GST invoice by invoice"},
    "bank_reconciliation": {
        "title": "Bank reconciliation", "pages": ("bank_statement",),
        "filters": ("amount",), "views": ("list", "total"),
        "about": "bank statement lines not matched with ERP entries, and ERP payments / receipts missing in the bank statement"},
    "duplicate_bills": {
        "title": "Purchase bills that may be entered twice", "pages": ("purchases",),
        "filters": ("party", "amount"), "views": ("list", "total"), "about": "duplicate or double entered vendor bills"},
    "books_check": {
        "title": "Accounting health check", "pages": ("accounting_posting_status",),
        "filters": (), "views": ("list",),
        "about": "are the books correct: mistakes, documents missing from the ledger, accounts that do not match"},

    "profit_loss": {
        "title": "Profit and loss", "pages": ("accounting_profit_loss", "profit_loss"),
        "filters": (), "views": ("list", "total", "by_month", "by_project", "compare"),
        "about": "profit, loss, margin, income against expense"},
    "expenses": {
        "title": "Expenses by account", "pages": ("accounting_profit_loss", "profit_loss", "accounting_cc_ledger"),
        "filters": ("account", "amount"), "views": ("list", "total", "by_month", "by_project", "compare"),
        "about": "how much was spent on a head such as cement, diesel, salary, rent (head goes in account)"},
    "balance_sheet": {
        "title": "Balance sheet", "pages": ("accounting_balance_sheet", "balance_sheet"),
        "filters": (), "views": ("list", "total"), "about": "assets and liabilities"},
    "trial_balance": {
        "title": "Trial balance", "pages": ("accounting_trial_balance",),
        "filters": ("account",), "views": ("list", "total"), "about": "debit / credit balance of all accounts"},
    "gst_summary": {
        "title": "GST summary", "pages": ("accounting_gst_summary",),
        "filters": (), "views": ("list", "total"), "about": "only the totals: GST collected, input credit, net GST payable; not for reconciling or bill wise GST"},
    "ledger": {
        "title": "Ledger", "pages": ("accounting_ledger", "accounting_vendor_ledger", "accounting_customer_ledger", "ledger_view",
                                     "accounting_bank_ledger", "accounting_cc_ledger"),
        "filters": ("party", "account"), "views": ("list", "total"),
        "about": "ledger / statement with every entry of ONE party, or of ONE bank, cash or account head (goes in account)"},
    "cash_flow": {
        "title": "Cash flow", "pages": ("cash_flow",),
        "filters": (), "views": ("list", "total"), "about": "expected money in and out, week by week, of one month"},
}

VIEWS = ("list", "total", *BY, "by_age", "compare")
SORTS = ("newest", "oldest", "largest", "smallest")
STATUSES = ("approved", "pending", "draft", "rejected", "sent_back", "any")
COMPARE = ("previous", "last_year")
PERIODS = ("today", "yesterday", "this_week", "last_week", "this_month", "last_month", "this_quarter",
           "last_quarter", "this_financial_year", "last_financial_year", "last_7_days", "last_30_days", "custom")
VIEW_NAMES = {"by_month": "by month", "by_party": "by party", "by_project": "by project", "by_status": "by status",
              "by_age": "by age", "compare": "as a comparison"}
FILTER_NAMES = {"party": "party", "doc_no": "document number", "status": "status", "amount": "amount",
                "account": "account head", "older_than_days": "age"}

MAX_STEPS = 4

PROMPT = """You plan how to answer a question about a company's finance records. You choose reports; you never answer the question yourself.
Today is {today}. The financial year runs 1 April to 31 March. Money is in INR (1 lakh = 100000, 1 crore = 10000000).
The question may be in English, Hindi, Bengali or a mix, with spelling mistakes.

Return only JSON: {{"steps": [step, ...]}}.
One step when one report answers the question. When it needs thinking (why, what to do, is it healthy, can we pay, what is wrong,
risk, full picture), choose 2 to {max_steps} steps whose results together answer it, the most important first.
A step has these keys. Leave out every key the question says nothing about; never guess a value.
{{
 "report": one name from the list below, or "none",
 "view": one of {views},
 "party": vendor or customer name as written,
 "account": expense head, bank, cash or account name as written,
 "project": project or site name or code as written,
 "doc_no": document number or part of it,
 "status": approval status, one of {statuses},
 "period": one of {periods},
 "date_from": "YYYY-MM-DD" or null, "date_to": "YYYY-MM-DD" or null (both only with period "custom"),
 "compare": "previous" (the period before) or "last_year", only with view "compare", else null,
 "older_than_days": number or null (only for unpaid invoices),
 "amount_min": number or null, "amount_max": number or null,
 "sort": one of {sorts},
 "limit": number of rows asked for,
 "chart": true when a chart, graph, picture or visual is asked for; then choose a "by_..." or "compare" view, by_month for a trend,
 "not_covered": any condition in the question this filter cannot express, in a few plain words for an office user (never a report
   or field name), or null. Matching with the GST portal or GSTR-2B / 2A is always not covered
}}
Reports, each with the views it has:
{reports}
Use "none" when the question is not about these (for example tax advice, stock, HR, or a request to change data).
View: "list" shows the details, "total" when only how much / how many is asked, "by_..." when a split is asked,
"compare" for increase, decrease, growth, or why a figure changed. "Top vendors" = by_party with sort largest.
Examples:
"ABC Traders last month purchase" -> {{"steps":[{{"report":"purchase_bills","view":"list","party":"ABC Traders","period":"last_month"}}]}}
"is mahine kitna sale hua" -> {{"steps":[{{"report":"sales_invoices","view":"total","period":"this_month"}}]}}
"bills above 5 lakh pending approval" -> {{"steps":[{{"report":"purchase_bills","view":"list","status":"pending","amount_min":500000}}]}}
"ABC ka hisab milao" -> {{"steps":[{{"report":"reconcile_vendors","view":"list","party":"ABC"}}]}}
"gst reconcile against purchase bill" -> {{"steps":[{{"report":"gst_reconcile_purchases","view":"list"}}]}}
"diesel kharcha month wise" -> {{"steps":[{{"report":"expenses","view":"by_month","account":"diesel"}}]}}
"which vendor bills are unpaid for 60 days" -> {{"steps":[{{"report":"unpaid_purchases","view":"list","older_than_days":60}}]}}
"which site is in loss" -> {{"steps":[{{"report":"profit_loss","view":"by_project"}}]}}
"purchase graph this year" -> {{"steps":[{{"report":"purchase_bills","view":"by_month","period":"this_financial_year","chart":true}}]}}
"why did profit fall last month" -> {{"steps":[{{"report":"profit_loss","view":"compare","period":"last_month"}},{{"report":"expenses","view":"compare","period":"last_month"}},{{"report":"sales_invoices","view":"compare","period":"last_month"}}]}}
"can we pay all vendors now" -> {{"steps":[{{"report":"bank_balances","view":"list"}},{{"report":"unpaid_purchases","view":"by_age"}},{{"report":"unpaid_sales","view":"by_party"}}]}}
"what is wrong in our accounts" -> {{"steps":[{{"report":"books_check","view":"list"}},{{"report":"reconcile_vendors","view":"list"}},{{"report":"bank_reconciliation","view":"list"}},{{"report":"duplicate_bills","view":"list"}}]}}
"how is the company doing" -> {{"steps":[{{"report":"profit_loss","view":"by_month"}},{{"report":"bank_balances","view":"list"}},{{"report":"unpaid_sales","view":"by_party"}},{{"report":"unpaid_purchases","view":"by_party"}}]}}
"""


class CannotAnswer(Exception):
    """The question was read, but this box cannot answer it. The text is shown to the user."""


NOT_UNDERSTOOD = "I could not understand that. Try for example: “ABC Traders purchase bills last month”."
OUTSIDE = ("I can answer about sales, purchases, payments, receipts, notes, journals, petty cash, unpaid invoices, "
           "reconciliation, ledgers, bank, GST, expenses, profit and loss, balance sheet and cash flow. "
           "This question is outside that.")
BAD_DATES = "I could not understand the dates. Please write them like 01-12-2026 to 31-12-2026."


def build_prompt(today):
    return PROMPT.format(today=today.strftime("%A, %Y-%m-%d"), views=list(VIEWS), statuses=list(STATUSES),
                         periods=list(PERIODS), sorts=list(SORTS), max_steps=MAX_STEPS,
                         reports="\n".join(f"- {name}: {r['about']} [{', '.join(r['views'])}]" for name, r in REPORTS.items()))


def steps_of(raw):
    """The steps of the AI's answer, without repeats; a single filter counts as one step."""
    steps = raw.get("steps") if isinstance(raw, dict) and "steps" in raw else [raw]
    if not isinstance(steps, list) or not steps:
        raise CannotAnswer(OUTSIDE if steps == [] else NOT_UNDERSTOOD)
    return [s for i, s in enumerate(steps) if s not in steps[:i]][:MAX_STEPS]


def clean_plan(raw, today):
    """A plan with only known values. Anything unexpected stops here: a filter that is silently
    dropped would give a wrong figure."""
    if not isinstance(raw, dict):
        raise CannotAnswer(NOT_UNDERSTOOD)
    report = raw.get("report")
    if report in (None, "none"):
        raise CannotAnswer(OUTSIDE)
    if not isinstance(report, str) or report not in REPORTS:
        raise CannotAnswer(NOT_UNDERSTOOD)
    spec = REPORTS[report]

    plan = {
        "report": report, "title": spec["title"],
        "view": _one_of(raw.get("view"), VIEWS) or "list",
        "status": _one_of(raw.get("status"), STATUSES),
        "sort": _one_of(raw.get("sort"), SORTS),
        "compare": _one_of(raw.get("compare"), COMPARE) or "previous",
        "amount_min": _number(raw.get("amount_min")), "amount_max": _number(raw.get("amount_max")),
        "older_than_days": _number(raw.get("older_than_days")),
        "not_covered": _text(raw.get("not_covered"), 200),
        **{k: _text(raw.get(k)) for k in ("party", "account", "project", "doc_no")},
        "today": today,
    }
    plan["chart"] = raw.get("chart") is True
    if plan["chart"] and plan["view"] in ("list", "total"):  # single documents make no chart: take the split that does
        wanted = ("by_month", "by_party", "by_project") if plan["party"] or plan["account"] else ("by_party", "by_month", "by_project")
        plan["view"] = next((v for v in wanted if v in spec["views"]), "list")
    limit = _number(raw.get("limit"))
    plan["limit"] = int(max(1, min(limit, MAX_ROWS))) if limit else None
    plan["from"], plan["to"] = _period(_one_of(raw.get("period"), PERIODS), raw, today)

    asked = {**{k: plan[k] for k in ("party", "account", "doc_no", "status")},
             "older_than_days": plan["older_than_days"] is not None,
             "amount": plan["amount_min"] is not None or plan["amount_max"] is not None}
    for name, value in asked.items():
        if value and name not in spec["filters"]:
            raise CannotAnswer(f"{spec['title']}: this cannot be filtered by {FILTER_NAMES[name]}.")
    if plan["view"] not in spec["views"]:
        plan["view_note"] = f"This cannot be shown {VIEW_NAMES[plan['view']]}, so here is the list."
        plan["view"] = "list"
    return plan


def _one_of(value, allowed):
    if value in (None, ""):
        return None
    if value not in allowed:
        raise CannotAnswer(NOT_UNDERSTOOD)
    return value


def _text(value, size=100):
    if value is None:
        return None
    if not isinstance(value, (str, int, float)):
        raise CannotAnswer(NOT_UNDERSTOOD)
    return str(value).strip()[:size] or None


def _number(value):
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise CannotAnswer(NOT_UNDERSTOOD)
    if not 0 <= number < 1e13:  # also refuses nan
        raise CannotAnswer(NOT_UNDERSTOOD)
    return number


# ── dates: worked out here, not by the AI ────────────────────────

DAY = timedelta(days=1)


def _day(value):
    if value in (None, ""):
        return None
    try:
        return datetime.strptime(str(value), "%Y-%m-%d").date()
    except ValueError:
        raise CannotAnswer(BAD_DATES)


def add_months(day, months):
    """The same day some months away; the last day when that month is shorter."""
    index = day.year * 12 + day.month - 1 + months
    first = date(index // 12, index % 12 + 1, 1)
    return min(first + DAY * (day.day - 1), (first + DAY * 32).replace(day=1) - DAY)


def fy_start(day):
    return date(day.year if day.month >= 4 else day.year - 1, 4, 1)


def _period(name, raw, today):
    """(first day, last day) of the period."""
    if name is None or name == "custom":
        first, last = _day(raw.get("date_from")), _day(raw.get("date_to"))
        if name == "custom" and not (first or last):
            raise CannotAnswer(BAD_DATES)
        if first and last and first > last:
            first, last = last, first
        return first, last
    if name == "today":
        return today, today
    if name == "yesterday":
        return today - DAY, today - DAY
    if name in ("last_7_days", "last_30_days"):
        return today - DAY * (6 if name == "last_7_days" else 29), today
    if name in ("this_week", "last_week"):
        monday = today - DAY * today.weekday() - DAY * (7 if name == "last_week" else 0)
        return monday, monday + DAY * 6
    month = today.replace(day=1)
    if name in ("this_month", "last_month"):
        start, months = month, 1
    elif name in ("this_quarter", "last_quarter"):
        start, months = add_months(month, -((month.month - 1) % 3)), 3
    else:
        start, months = fy_start(today), 12
    if name.startswith("last_"):
        start = add_months(start, -months)
    return start, add_months(start, months) - DAY


def compare_periods(plan):
    """((first, last) now, (first, last) before). A period that is still running is compared with the
    same days of the one before: 1–2 January with 1–2 December, not with all of December."""
    today = plan["today"]
    first, last = plan["from"], plan["to"]
    if not first:  # nothing said: the last full month
        last = today.replace(day=1) - DAY
        first = last.replace(day=1)
    last = last or today
    if first > today:
        raise CannotAnswer("That period has not started yet, so there is nothing to compare.")
    end = min(last, today)
    if plan["compare"] == "last_year":
        return (first, end), (add_months(first, -12), add_months(end, -12))
    if first.day == 1 and (last + DAY).day == 1:  # whole months
        months = (last.year - first.year) * 12 + last.month - first.month + 1
        before = add_months(first, -months)
        return (first, end), (before, first - DAY if end == last else add_months(end, -months))
    days = last - first + DAY
    return (first, end), (first - days, end - days)


def months_between(first, last):
    """[(first day, last day)] of each month, the two ends cut to the period."""
    out, start = [], first
    while start <= last:
        end = min(add_months(start.replace(day=1), 1) - DAY, last)
        out.append((start, end))
        start = end + DAY
    return out

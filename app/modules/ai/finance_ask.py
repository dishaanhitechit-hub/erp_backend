"""
Ask Finance: a question in plain words -> rows from the finance tables.

The AI never sees or touches the database. It gets only the question and answers with a small
filter ("plan"): which report, which party, project, period, status… The plan is checked here and
run as ordinary queries, so every figure comes from the database, and the user sees only the
projects and pages he or she has permission for (same rule as the 360 search).
"""
import re
from datetime import date, datetime, timedelta

from sqlalchemy import Numeric, and_, case, cast, func, literal, null, or_, select, union_all

from app.extensions import db
from app.models.accounting import AccountingLedger, AccountingLedgerLine
from app.models.bankCash import BankCash
from app.models.ogSaleOrder import OgSaleOrderMaster
from app.models.project import Project
from app.models.saleBill import SaleBillMaster, SaleBillSource
from app.models.vendor import Vendor
from app.modules.ai.sarvam import IST, AiError, ask_json, check_daily_limit
from app.modules.finance.accounting.ledger_service import get_outstanding_payables, get_outstanding_receivables
from app.modules.search.deep_service import _meta, _pages
from app.modules.traceability.access import TraceAccess
from app.modules.traceability.workbench_service import _like

FEATURE = "finance_ask"
MAX_QUESTION = 300
MAX_ROWS = 100
DEFAULT_ROWS = 20

# report: (title, document types)
DOCUMENTS = {
    "sales_invoices": ("Sales invoices", ("SALE_BILL",)),
    "proforma_invoices": ("Proforma invoices", ("SALE_BILL",)),
    "purchase_bills": ("Purchase bills", ("PURCHASE_BILL",)),
    "payments": ("Payments made", ("BILL_PAYMENT", "PAYMENT_VOUCHER")),
    "receipts": ("Receipts from customers", ("SALE_RECEIPT_BILLING",)),
    "debit_notes": ("Debit notes", ("DEBIT_NOTE",)),
    "credit_notes": ("Credit notes", ("CREDIT_NOTE",)),
    "journals": ("Journal entries", ("JOURNAL",)),
    "contra_entries": ("Contra entries", ("CONTRA_ENTRY",)),
    "petty_cash": ("Petty cash dockets", ("PETTY_CASH_VOUCHER",)),
}
# report: (title, page codes)
BALANCES = {
    "payables": ("Outstanding payables (we have to pay)", ("accounting_outstanding_payables",)),
    "receivables": ("Outstanding receivables (we will get)", ("accounting_outstanding_receivables",)),
    "bank_balances": ("Bank and cash balances", ("accounting_bank_ledger",)),
}
NO_PARTY = {"journals", "contra_entries", "petty_cash", "bank_balances"}

VIEWS = ("list", "total", "by_month", "by_party", "by_project", "by_status")
SORTS = ("newest", "oldest", "largest", "smallest")
STATUSES = ("approved", "pending", "draft", "rejected", "sent_back", "any")
PERIODS = ("today", "yesterday", "this_week", "last_week", "this_month", "last_month", "this_quarter",
           "last_quarter", "this_financial_year", "last_financial_year", "last_7_days", "last_30_days", "custom")
STATUS_LABELS = {"approved": "Approved", "pending": "Waiting for approval", "draft": "Draft",
                 "rejected": "Rejected", "sent_back": "Sent back", "any": "Any status"}

PROMPT = """You turn a question about a company's finance records into ONE JSON filter. You never answer the question yourself.
Today is {today}. The financial year runs 1 April to 31 March. Money is in INR (1 lakh = 100000, 1 crore = 10000000).
The question may be in English, Hindi, Bengali or a mix, with spelling mistakes.

Return only this JSON object. Use null for anything the question does not say; never guess a value.
{{
 "report": one of {reports}, or "none",
 "view": one of {views},
 "party": vendor or customer name as written, or null,
 "project": project or site name or code as written, or null,
 "doc_no": document number or part of it, or null,
 "status": one of {statuses}, or null,
 "period": one of {periods}, or null,
 "date_from": "YYYY-MM-DD" or null, "date_to": "YYYY-MM-DD" or null (both only with period "custom"),
 "amount_min": number or null, "amount_max": number or null,
 "sort": one of {sorts}, or null,
 "limit": number of rows asked for, or null,
 "not_covered": short English text naming any condition in the question this filter cannot express, or null
}}
Reports: sales_invoices = sale / billing to customers; purchase_bills = purchases, vendor bills, expense bills; payments = money paid out to vendors;
receipts = money received from customers; petty_cash = petty cash or expense dockets; payables = what we still owe; receivables = what is still due to us;
bank_balances = money in bank or cash now.
Use "none" when the question is not about these reports (for example profit, tax advice, stock, HR, or a request to change data).
View: "list" shows the documents, "total" when only how much / how many is asked, "by_..." when a split is asked.
"Top vendors" or "which customer most" = by_party with sort largest.
Examples:
"ABC Traders last month purchase" -> report purchase_bills, view list, party "ABC Traders", period last_month
"is mahine kitna sale hua" -> report sales_invoices, view total, period this_month
"bills above 5 lakh pending approval" -> report purchase_bills, view list, status pending, amount_min 500000
"how much do we owe to ABC" -> report payables, view list, party "ABC"
"""


class CannotAnswer(Exception):
    """The question was read, but this box cannot answer it. The text is shown to the user."""


# ── entry point ──────────────────────────────────────────────────

def ask(question, user_id):
    """{title, filters, notes, columns, rows, summary} or {message} when it cannot be answered."""
    question = " ".join(str(question or "").split())
    if len(question) < 3:
        raise AiError("Please type a question", 400)
    if len(question) > MAX_QUESTION:
        raise AiError(f"Please keep the question under {MAX_QUESTION} letters", 400)

    access = TraceAccess(user_id)
    if not _may_ask(access):
        raise AiError("You do not have permission to see finance records", 403)
    check_daily_limit(user_id, FEATURE)

    today = (datetime.utcnow() + IST).date()
    plan = ask_json(build_prompt(today), question, user_id, FEATURE)
    try:
        return run_plan(clean_plan(plan, today), access)
    except CannotAnswer as exc:
        return {"message": str(exc)}


def build_prompt(today):
    return PROMPT.format(today=today.strftime("%A, %Y-%m-%d"), reports=list(DOCUMENTS) + list(BALANCES),
                         views=list(VIEWS), statuses=list(STATUSES), periods=list(PERIODS), sorts=list(SORTS))


def _report_pages(report):
    if report in BALANCES:
        return [BALANCES[report][1]]
    return [_pages(t) for t in DOCUMENTS[report][1]]


def _may_ask(access):
    return any(access.projects_for_pages(pages) != []
               for report in [*DOCUMENTS, *BALANCES] for pages in _report_pages(report))


# ── checking what the AI sent ────────────────────────────────────

NOT_UNDERSTOOD = "I could not understand that. Try for example: “ABC Traders purchase bills last month”."


def clean_plan(raw, today):
    """A plan with only known values. Anything unexpected stops here: a filter that is silently
    dropped would give a wrong figure."""
    if not isinstance(raw, dict):
        raise CannotAnswer(NOT_UNDERSTOOD)
    report = raw.get("report")
    if report in (None, "none"):
        raise CannotAnswer("I can answer about sales, purchases, payments, receipts, debit and credit notes, journals, "
                           "contra, petty cash, outstanding amounts and bank balances. This question is outside that.")
    if report not in DOCUMENTS and report not in BALANCES:
        raise CannotAnswer(NOT_UNDERSTOOD)

    plan = {
        "report": report,
        "view": _one_of(raw.get("view"), VIEWS) or "list",
        "status": _one_of(raw.get("status"), STATUSES),
        "sort": _one_of(raw.get("sort"), SORTS),
        "party": _text(raw.get("party")), "project": _text(raw.get("project")), "doc_no": _text(raw.get("doc_no")),
        "amount_min": _number(raw.get("amount_min")), "amount_max": _number(raw.get("amount_max")),
        "not_covered": _text(raw.get("not_covered"), 200),
    }
    limit = _number(raw.get("limit"))
    plan["limit"] = int(max(1, min(limit, MAX_ROWS))) if limit else DEFAULT_ROWS
    plan["from"], plan["to"] = _period(_one_of(raw.get("period"), PERIODS), raw, today)
    if plan["party"] and report in NO_PARTY:
        raise CannotAnswer(f"{_title(report)} are not kept by party, so I cannot filter them by “{plan['party']}”.")
    return plan


def _title(report):
    return (DOCUMENTS.get(report) or BALANCES[report])[0]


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


def _day(value):
    if value in (None, ""):
        return None
    try:
        return datetime.strptime(str(value), "%Y-%m-%d").date()
    except ValueError:
        raise CannotAnswer("I could not understand the dates. Please write them like 01-12-2026 to 31-12-2026.")


def _add_months(first, months):
    index = first.year * 12 + first.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def _period(name, raw, today):
    """(first day, last day) of the period; the dates are worked out here, not by the AI."""
    day = timedelta(days=1)
    if name is None or name == "custom":
        first, last = _day(raw.get("date_from")), _day(raw.get("date_to"))
        if name == "custom" and not (first or last):
            raise CannotAnswer("I could not understand the dates. Please write them like 01-12-2026 to 31-12-2026.")
        if first and last and first > last:
            first, last = last, first
        return first, last
    if name == "today":
        return today, today
    if name == "yesterday":
        return today - day, today - day
    if name in ("last_7_days", "last_30_days"):
        return today - day * (6 if name == "last_7_days" else 29), today
    if name in ("this_week", "last_week"):
        monday = today - day * today.weekday() - day * (7 if name == "last_week" else 0)
        return monday, monday + day * 6
    month = today.replace(day=1)
    if name in ("this_month", "last_month"):
        start, months = month, 1
    elif name in ("this_quarter", "last_quarter"):
        start, months = _add_months(month, -((month.month - 1) % 3)), 3
    else:
        start, months = date(today.year if today.month >= 4 else today.year - 1, 4, 1), 12
    if name.startswith("last_"):
        start = _add_months(start, -months)
    return start, _add_months(start, months) - day


# ── running it ───────────────────────────────────────────────────

def run_plan(plan, access):
    filters, notes = [], []
    allowed = [access.projects_for_pages(pages) for pages in _report_pages(plan["report"])]
    if all(a == [] for a in allowed):
        raise CannotAnswer(f"You do not have permission to see {_title(plan['report']).lower()}.")

    if plan["project"]:
        found = _find_projects(plan["project"], access)
        allowed = [found_codes(found, a) for a in allowed]
        if all(a == [] for a in allowed):
            raise CannotAnswer(f"I did not find a project “{plan['project']}” that you can see here.")
        used = [p for p in found if any(p["code"] in a for a in allowed)]
        filters.append(["Project", _names([p["name"] or p["code"] for p in used])])
    else:
        filters.append(["Project", "All projects" if None in allowed else "All projects you can see"])

    vendor_ids = None
    if plan["party"]:
        parties = _find_parties(plan["party"])
        if not parties:
            raise CannotAnswer(f"I did not find a vendor or customer named “{plan['party']}”.")
        vendor_ids = [p.id for p in parties]
        filters.append(["Party", _names([p.ledger_name for p in parties])])
    if plan["not_covered"]:
        notes.append(f"This part of the question is not applied: {plan['not_covered']}")

    runner = _run_balances if plan["report"] in BALANCES else _run_documents
    out = runner(plan, allowed, vendor_ids, filters, notes)
    return {"title": _title(plan["report"]), "filters": filters, "notes": notes, **out}


def found_codes(found, allowed):
    return [p["code"] for p in found if allowed is None or p["code"] in allowed]


def _names(names):
    return ", ".join(names[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else "")


def _words_match(text, wanted):
    text = (text or "").lower()
    return all(w in text for w in wanted.lower().split())


def _find_projects(wanted, access):
    projects = access.projects()
    exact = [p for p in projects if wanted.lower() in ((p["code"] or "").lower(), (p["name"] or "").lower())]
    return exact or [p for p in projects if _words_match(f"{p['code']} {p['name']}", wanted)]


def _find_parties(wanted):
    """Every party whose name has all the words; an exact name or code wins."""
    exact = Vendor.query.filter(or_(func.lower(Vendor.ledger_name) == wanted.lower(),
                                    func.lower(Vendor.ledger_code) == wanted.lower())).all()
    if exact:
        return exact
    words = [Vendor.ledger_name.ilike(_like(w), escape="\\") for w in re.split(r"\s+", wanted) if w]
    return Vendor.query.filter(and_(*words)).order_by(Vendor.ledger_name).all()


def _date_label(first, last):
    f, t = (d.strftime("%d-%m-%Y") if d else None for d in (first, last))
    if first and last:
        return f if first == last else f"{f} to {t}"
    return f"From {f}" if first else f"Up to {t}"


def _rupees(value):
    return f"₹{value:,.0f}"


# documents

def _party_column(doc_type, model):
    """SQL for the vendor / customer of a document."""
    if doc_type == "SALE_BILL":  # the order on the bill, else the order of its first source
        own = (select(OgSaleOrderMaster.debtor_id).where(OgSaleOrderMaster.id == SaleBillMaster.sale_order_id)
               .correlate(SaleBillMaster).scalar_subquery())
        source = (select(OgSaleOrderMaster.debtor_id)
                  .join(SaleBillSource, SaleBillSource.sale_order_id == OgSaleOrderMaster.id)
                  .where(SaleBillSource.sale_bill_id == SaleBillMaster.id)
                  .order_by(SaleBillSource.id).limit(1).correlate(SaleBillMaster).scalar_subquery())
        return func.coalesce(own, source)
    if doc_type == "SALE_RECEIPT_BILLING":
        return (select(OgSaleOrderMaster.debtor_id).where(OgSaleOrderMaster.id == model.og_sale_order_id)
                .correlate(model).scalar_subquery())
    column = getattr(model, "vendor_id", None)
    return column if column is not None else cast(null(), db.Integer)


def _document_select(doc_type, plan, allowed):
    meta = _meta(doc_type)
    model = meta["model"]
    zero = cast(literal(0), Numeric)
    stmt = select(
        literal(doc_type).label("doc_type"), model.id.label("doc_id"),
        getattr(model, meta["no"]).label("doc_no"), getattr(model, meta["date"]).label("doc_date"),
        model.project_code.label("project_code"), model.workflow_status.label("status"),
        _party_column(doc_type, model).label("party_id"),
        func.coalesce(getattr(model, meta["amount"]), 0).label("amount"),
        (func.coalesce(model.basic_amount, 0) if hasattr(model, "basic_amount") else zero).label("basic"),
        (func.coalesce(model.gst_amount, 0) if hasattr(model, "gst_amount") else zero).label("gst"),
    ).where(func.coalesce(model.status, "Active") == "Active")
    if allowed is not None:
        stmt = stmt.where(model.project_code.in_(allowed))
    if doc_type == "SALE_BILL":
        proforma = model.mode.ilike("%proforma%")
        stmt = stmt.where(proforma if plan["report"] == "proforma_invoices" else ~proforma)
    return stmt


def _status_filter(column, status):
    return {
        "approved": column == "Approved",
        "pending": column.ilike("pending%"),
        "draft": column == "Draft",
        "rejected": column == "Rejected",
        "sent_back": column.in_(("Reback", "Rebacked", "Correction")),
        "any": func.coalesce(column, "") != "Cancelled",
    }[status]


def _run_documents(plan, allowed, vendor_ids, filters, notes):
    types = DOCUMENTS[plan["report"]][1]
    docs = union_all(*[_document_select(t, plan, a) for t, a in zip(types, allowed) if a != []]).subquery()
    c = docs.c

    status = plan["status"] or ("any" if plan["doc_no"] or plan["view"] == "by_status" else "approved")
    filters.append(["Status", STATUS_LABELS[status]])
    if not plan["status"] and status == "approved":
        notes.append("Only approved documents are counted. Add “all status” to your question to include the others.")
    where = [_status_filter(c.status, status)]
    if vendor_ids is not None:
        where.append(c.party_id.in_(vendor_ids))
    if plan["doc_no"]:
        where.append(c.doc_no.ilike(_like(plan["doc_no"]), escape="\\"))
        filters.append(["Number", plan["doc_no"]])
    if plan["from"]:
        where.append(c.doc_date >= plan["from"])
    if plan["to"]:
        where.append(c.doc_date <= plan["to"])
    filters.append(["Date", _date_label(plan["from"], plan["to"]) if plan["from"] or plan["to"] else "All dates"])
    where += _amount_filter(c.amount, plan, filters)

    count, amount, basic, gst = db.session.execute(
        select(func.count(), func.coalesce(func.sum(c.amount), 0), func.coalesce(func.sum(c.basic), 0),
               func.coalesce(func.sum(c.gst), 0)).select_from(docs).where(*where)).one()
    summary = {"count": count, "amount": float(amount)}
    if gst:
        summary.update(basic=float(basic), gst=float(gst))

    if plan["view"] == "total" or not count:
        return {"summary": summary, "columns": [], "rows": []}
    if plan["view"] == "list":
        return {"summary": summary, **_list_documents(docs, where, plan)}
    return {"summary": summary, **_group_documents(docs, where, plan)}


def _amount_filter(column, plan, filters):
    low, high = plan["amount_min"], plan["amount_max"]
    where = []
    if low is not None:
        where.append(column >= low)
    if high is not None:
        where.append(column <= high)
    if where:
        filters.append(["Amount", " to ".join(
            x for x in (f"from {_rupees(low)}" if low is not None else "", _rupees(high) if high is not None else "") if x
        ) if low is not None else f"up to {_rupees(high)}"])
    return where


def _list_documents(docs, where, plan):
    c = docs.c
    order = {"oldest": (c.doc_date.asc(), c.doc_id.asc()), "largest": (c.amount.desc(), c.doc_id.desc()),
             "smallest": (c.amount.asc(), c.doc_id.desc())}.get(plan["sort"], (c.doc_date.desc(), c.doc_id.desc()))
    rows = db.session.execute(
        select(docs, Vendor.ledger_name, Project.project_name).select_from(docs)
        .outerjoin(Vendor, Vendor.id == c.party_id).outerjoin(Project, Project.project_code == c.project_code)
        .where(*where).order_by(*order).limit(plan["limit"])).all()
    columns = [["no", "Number", "link"], ["amount", "Amount", "amount"], ["date", "Date", "date"],
               ["project", "Project", "text"], ["status", "Status", "text"]]
    if plan["report"] not in NO_PARTY:
        columns.insert(3, ["party", "Party", "text"])
    return {"columns": columns, "rows": [{
        "docType": r.doc_type, "docId": r.doc_id, "no": r.doc_no, "date": r.doc_date.strftime("%Y-%m-%d"),
        "party": r.ledger_name, "project": r.project_name or r.project_code, "status": r.status,
        "amount": float(r.amount),
    } for r in rows]}


def _group_documents(docs, where, plan):
    c = docs.c
    view = plan["view"]
    if view == "by_party" and plan["report"] in NO_PARTY:
        raise CannotAnswer(f"{_title(plan['report'])} are not kept by party.")
    source = docs
    if view == "by_party":
        source = docs.outerjoin(Vendor, Vendor.id == c.party_id)
        keys, name, label = [c.party_id, Vendor.ledger_name], func.coalesce(Vendor.ledger_name, "No party"), "Party"
    elif view == "by_project":
        source = docs.outerjoin(Project, Project.project_code == c.project_code)
        keys = [c.project_code, Project.project_name]
        name, label = func.coalesce(Project.project_name, c.project_code), "Project"
    elif view == "by_status":
        keys, name, label = [c.status], func.coalesce(c.status, "-"), "Status"
    else:
        # one shared expression: two separate to_char() calls get different bind names and Postgres
        # then refuses the GROUP BY
        month = func.to_char(c.doc_date, literal("YYYY-MM", literal_execute=True))
        keys, name, label = [month], month, "Month"

    total = func.sum(c.amount)
    if plan["sort"] in ("largest", "smallest") or view != "by_month":
        order = total.asc() if plan["sort"] == "smallest" else total.desc()
    else:
        order = month.desc() if plan["sort"] == "newest" else month.asc()
    limit = plan["limit"] if plan["limit"] != DEFAULT_ROWS else MAX_ROWS
    rows = db.session.execute(select(name.label("name"), func.count().label("n"), total.label("amount"))
                              .select_from(source).where(*where).group_by(*keys).order_by(order).limit(limit)).all()
    return {"columns": [["name", label, "month" if view == "by_month" else "text"], ["count", "Documents", "number"],
                        ["amount", "Amount", "amount"]],
            "rows": [{"name": r.name, "count": r.n, "amount": float(r.amount)} for r in rows]}


# balances (from the accounting ledger)

def _run_balances(plan, allowed, vendor_ids, filters, notes):
    if plan["view"] in ("by_month", "by_project", "by_status"):
        raise CannotAnswer("Balances can be shown by party or as one total, not split that way.")
    if plan["status"] or plan["doc_no"]:
        raise CannotAnswer("Balances come from the ledger, so they cannot be filtered by status or document number.")
    if plan["from"] and plan["to"] != plan["from"]:
        notes.append("A balance is always up to one day, so the start date is not used.")
    as_of, codes = plan["to"], allowed[0]
    filters.append(["Date", _date_label(None, as_of) if as_of else "Up to now"])

    if plan["report"] == "bank_balances":
        rows, label = _bank_rows(as_of, codes), "Bank / cash account"
    else:
        report = get_outstanding_payables if plan["report"] == "payables" else get_outstanding_receivables
        params = {"project_codes": codes, "as_of_date": as_of.isoformat() if as_of else None}
        data = report(params)[0]["data"]["rows"]
        rows = [{"name": r["ledgerName"], "amount": r["outstanding"]} for r in data
                if vendor_ids is None or r["vendorId"] in vendor_ids]
        label = "Party"

    low, high = plan["amount_min"], plan["amount_max"]
    _amount_filter(literal(0), plan, filters)
    rows = [r for r in rows if (low is None or r["amount"] >= low) and (high is None or r["amount"] <= high)]
    rows.sort(key=lambda r: r["amount"], reverse=plan["sort"] != "smallest")
    summary = {"count": len(rows), "amount": round(sum(r["amount"] for r in rows), 2)}
    if plan["view"] == "total":
        return {"summary": summary, "columns": [], "rows": []}
    return {"summary": summary, "columns": [["name", label, "text"], ["amount", "Balance", "amount"]],
            "rows": rows[:plan["limit"]]}


def _bank_rows(as_of, codes):
    signed = case((AccountingLedgerLine.dr_cr == "Dr", AccountingLedgerLine.amount), else_=-AccountingLedgerLine.amount)
    stmt = (select(BankCash, func.sum(signed))
            .join(AccountingLedgerLine, AccountingLedgerLine.bank_cash_id == BankCash.id)
            .join(AccountingLedger, AccountingLedger.id == AccountingLedgerLine.posting_id)
            .where(AccountingLedgerLine.account_type == "BankCash", AccountingLedger.is_reversal.is_(False),
                   AccountingLedger.is_reversed.is_(False)).group_by(BankCash.id))
    if as_of:
        stmt = stmt.where(AccountingLedger.posting_date <= as_of)
    if codes is not None:
        stmt = stmt.where(AccountingLedger.project_code.in_(codes))
    rows = []
    for bank, amount in db.session.execute(stmt).all():
        last = (bank.bank_account_number or "")[-4:]
        name = bank.bank_name or bank.bank_holder_name or bank.bank_code
        rows.append({"name": f"{name} (…{last})" if last else name, "amount": float(amount)})
    return rows

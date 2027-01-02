"""
Ask Finance: a question in plain words -> figures from the finance tables.

The AI never sees or touches the database. It gets only the question and answers with a small
filter ("plan", see finance_plan.py): which report, party, project, period, status… The plan is
checked and run here as ordinary queries, so every figure comes from the database, and the user sees
only the projects and pages he or she has permission for (same rule as the 360 search).

Here: the entry point, document lists and ledger balances. finance_reports.py: unpaid invoices,
reconciliation, checks, profit and loss, ledgers…
"""
import logging
import re
import time
from datetime import datetime

from sqlalchemy import Numeric, and_, case, cast, func, literal, null, or_, select, union_all

from app.extensions import db
from app.models.accounting import AccountingLedger, AccountingLedgerLine
from app.models.bankCash import BankCash
from app.models.ogSaleOrder import OgSaleOrderMaster
from app.models.project import Project
from app.models.saleBill import SaleBillMaster, SaleBillSource
from app.models.vendor import Vendor
from app.modules.ai import finance_reports, finance_think
from app.modules.ai.finance_plan import (
    DEFAULT_ROWS, MAX_ROWS, REPORTS, CannotAnswer, build_prompt, clean_plan, compare_periods, steps_of,
)
from app.modules.ai.finance_reports import change_rows, change_findings, date_label, rupees
from app.modules.ai.sarvam import IST, AiError, ask_json, check_daily_limit
from app.modules.finance.accounting.ledger_service import get_outstanding_payables, get_outstanding_receivables
from app.modules.search.deep_service import _meta, _pages
from app.modules.traceability.access import TraceAccess
from app.modules.traceability.workbench_service import _like

log = logging.getLogger(__name__)

FEATURE = "finance_ask"
MAX_QUESTION = 300
MAX_SECONDS = 26  # for the whole answer; Gunicorn ends a request after 30
NARROW = ("party", "account", "doc_no", "status", "amount_min", "amount_max", "older_than_days", "from", "to")
STATUS_LABELS = {"approved": "Approved", "pending": "Waiting for approval", "draft": "Draft",
                 "rejected": "Rejected", "sent_back": "Sent back", "any": "Any status"}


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

    started = time.monotonic()
    today = (datetime.utcnow() + IST).date()
    raw = ask_json(build_prompt(today), question, user_id, FEATURE, max_tokens=900)
    try:
        answer = run_steps(steps_of(raw), today, access, user_id)
    except CannotAnswer as exc:
        log.info("Ask Finance could not answer: %s", question)  # shows which report to add next
        return {"message": str(exc)}
    advice = finance_think.advise(question, answer, user_id, MAX_SECONDS - (time.monotonic() - started))
    return {**answer, "advice": advice} if advice else answer


def run_steps(steps, today, access, user_id):
    """One step: its answer. Several: {parts, findings}, where a step that cannot be answered only says why."""
    done = []
    for raw in steps:
        try:
            plan = clean_plan(raw, today)
            done.append((plan, run_plan(plan, access, user_id)))
        except CannotAnswer as exc:
            done.append((None, {"message": str(exc)}))
    answers = [a for p, a in done if p]
    if not answers:
        raise CannotAnswer(done[0][1]["message"])
    for plan, _ in done:
        if plan and plan["not_covered"]:
            log.info("Ask Finance left out: %s", plan["not_covered"])
    if len(done) == 1:
        return answers[0]
    return {"parts": [a for _, a in done],
            "findings": finance_think.together([(p["report"], any(p[k] is not None for k in NARROW), a) for p, a in done if p])}


def _report_pages(report):
    """Page codes that open the report: one entry per document type."""
    spec = REPORTS[report]
    return [_pages(t) for t in spec["types"]] if "types" in spec else [spec["pages"]]


def _may_ask(access):
    return any(access.projects_for_pages(pages) != []
               for report in REPORTS for pages in _report_pages(report))


# ── running it ───────────────────────────────────────────────────

def run_plan(plan, access, user_id):
    filters, notes = [], []
    spec = REPORTS[plan["report"]]
    allowed = [access.projects_for_pages(pages) for pages in _report_pages(plan["report"])]
    if all(a == [] for a in allowed):
        raise CannotAnswer(f"You do not have permission to see this: {plan['title']}.")

    if plan["project"]:
        found = _find_projects(plan["project"], access)
        allowed = [found_codes(found, a) for a in allowed]
        if all(a == [] for a in allowed):
            raise CannotAnswer(f"I did not find a project “{plan['project']}” that you can see here.")
        used = [p for p in found if any(p["code"] in a for a in allowed)]
        filters.append(["Project", names([p["name"] or p["code"] for p in used])])
    else:
        filters.append(["Project", "All projects" if None in allowed else "All projects you can see"])

    parties = None
    if plan["party"]:
        parties = _find_parties(plan["party"])
        if not parties:
            raise CannotAnswer(f"I did not find a vendor or customer named “{plan['party']}”.")
        filters.append(["Party", names([p.ledger_name for p in parties])])
    if plan["not_covered"]:
        notes.append(f"This part of the question is not applied: {plan['not_covered']}")

    if plan.get("view_note"):
        notes.append(plan["view_note"])

    vendor_ids = None if parties is None else [p.id for p in parties]
    if "types" in spec:
        out = _run_documents(plan, allowed, vendor_ids, filters, notes)
    elif plan["report"] in ("payables", "receivables", "bank_balances"):
        out = _run_balances(plan, allowed[0], vendor_ids, filters, notes)
    else:
        out = finance_reports.run(finance_reports.Ask(plan, access, user_id, allowed[0], parties, filters, notes))
    return {"title": plan["title"], "filters": filters, "notes": notes, "columns": [], "rows": [], "chart": plan["chart"], **out}


def found_codes(found, allowed):
    return [p["code"] for p in found if allowed is None or p["code"] in allowed]


def names(items):
    return ", ".join(items[:4]) + (f" and {len(items) - 4} more" if len(items) > 4 else "")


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
    ).where(or_(func.coalesce(model.status, "Active") == "Active", model.workflow_status == "Rejected"))  # rejecting makes it Inactive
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
    types = REPORTS[plan["report"]]["types"]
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
    where += _amount_filter(c.amount, plan, filters)
    if plan["view"] == "compare":
        return _compare_documents(docs, where, plan, filters)

    where += _between(c.doc_date, plan["from"], plan["to"])
    filters.append(["Date", date_label(plan["from"], plan["to"])])
    count, amount, basic, gst = db.session.execute(
        select(func.count(), func.coalesce(func.sum(c.amount), 0), func.coalesce(func.sum(c.basic), 0),
               func.coalesce(func.sum(c.gst), 0)).select_from(docs).where(*where)).one()
    summary = {"count": count, "amount": float(amount)}
    if gst:
        summary.update(basic=float(basic), gst=float(gst))

    if plan["view"] == "total" or not count:
        return {"summary": summary}
    if plan["view"] == "list":
        return {"summary": summary, "totalRows": count, **_list_documents(docs, where, plan)}
    return {"summary": summary, **_group_documents(docs, where, plan)}


def _between(column, first, last):
    return [x for x in (column >= first if first else None, column <= last if last else None) if x is not None]


def _has_party(report):
    return "party" in REPORTS[report]["filters"]


def _compare_documents(docs, where, plan, filters):
    """Two periods side by side, and which parties (or projects) made the change."""
    c = docs.c
    now, before = compare_periods(plan)
    filters += [["Now", date_label(*now)], ["Before", date_label(*before)]]
    if _has_party(plan["report"]):
        label, name = "Party", func.coalesce(Vendor.ledger_name, "No party")
        source, key = docs.outerjoin(Vendor, Vendor.id == c.party_id), [c.party_id, Vendor.ledger_name]
    else:
        label, name = "Project", func.coalesce(Project.project_name, c.project_code)
        source, key = docs.outerjoin(Project, Project.project_code == c.project_code), [c.project_code, Project.project_name]

    def totals(period):
        rows = db.session.execute(select(key[0], name, func.sum(c.amount)).select_from(source)
                                  .where(*where, *_between(c.doc_date, *period)).group_by(*key)).all()
        return {k: (n, float(a)) for k, n, a in rows}

    new, old = totals(now), totals(before)
    rows = change_rows({k: (new.get(k) or old[k])[0] for k in {*new, *old}},
                       {k: v for k, (_, v) in new.items()}, {k: v for k, (_, v) in old.items()})
    return change_findings(plan["title"], label, rows, plan["limit"] or DEFAULT_ROWS)


def _amount_filter(column, plan, filters):
    low, high = plan["amount_min"], plan["amount_max"]
    where = []
    if low is not None:
        where.append(column >= low)
    if high is not None:
        where.append(column <= high)
    if where:
        filters.append(["Amount", " to ".join(
            x for x in (f"from {rupees(low)}" if low is not None else "", rupees(high) if high is not None else "") if x
        ) if low is not None else f"up to {rupees(high)}"])
    return where


def _list_documents(docs, where, plan):
    c = docs.c
    order = {"oldest": (c.doc_date.asc(), c.doc_id.asc()), "largest": (c.amount.desc(), c.doc_id.desc()),
             "smallest": (c.amount.asc(), c.doc_id.desc())}.get(plan["sort"], (c.doc_date.desc(), c.doc_id.desc()))
    rows = db.session.execute(
        select(docs, Vendor.ledger_name, Project.project_name).select_from(docs)
        .outerjoin(Vendor, Vendor.id == c.party_id).outerjoin(Project, Project.project_code == c.project_code)
        .where(*where).order_by(*order).limit(plan["limit"] or DEFAULT_ROWS)).all()
    columns = [["no", "Number", "link"], ["amount", "Amount", "amount"], ["date", "Date", "date"],
               ["project", "Project", "text"], ["status", "Status", "text"]]
    if _has_party(plan["report"]):
        columns.insert(3, ["party", "Party", "text"])
    return {"columns": columns, "rows": [{
        "docType": r.doc_type, "docId": r.doc_id, "no": r.doc_no, "date": r.doc_date.strftime("%Y-%m-%d"),
        "party": r.ledger_name, "project": r.project_name or r.project_code, "status": r.status,
        "amount": float(r.amount),
    } for r in rows]}


def _group_documents(docs, where, plan):
    c = docs.c
    view = plan["view"]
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
    rows = db.session.execute(select(name.label("name"), func.count().label("n"), total.label("amount"))
                              .select_from(source).where(*where).group_by(*keys).order_by(order).limit(plan["limit"] or MAX_ROWS)).all()
    return {"columns": [["name", label, "month" if view == "by_month" else "text"], ["count", "Documents", "number"],
                        ["amount", "Amount", "amount"]],
            "rows": [{"name": r.name, "count": r.n, "amount": float(r.amount)} for r in rows]}


# balances (from the accounting ledger)

def _run_balances(plan, codes, vendor_ids, filters, notes):
    if plan["from"] and plan["to"] != plan["from"]:
        notes.append("A balance is always up to one day, so the start date is not used.")
    as_of = plan["to"]
    filters.append(["Date", date_label(None, as_of) if as_of else "Up to now"])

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
        return {"summary": summary}
    return {"summary": summary, "columns": [["name", label, "text"], ["amount", "Balance", "amount"]],
            "rows": rows[:plan["limit"] or DEFAULT_ROWS], "totalRows": len(rows)}


def _bank_rows(as_of, codes):
    signed = case((AccountingLedgerLine.dr_cr == "Dr", AccountingLedgerLine.amount), else_=-AccountingLedgerLine.amount)
    stmt = (select(BankCash.bank_account_number, func.coalesce(BankCash.bank_name, BankCash.bank_holder_name, BankCash.bank_code), func.sum(signed))
            .join(AccountingLedgerLine, AccountingLedgerLine.bank_cash_id == BankCash.id)
            .join(AccountingLedger, AccountingLedger.id == AccountingLedgerLine.posting_id)
            .where(AccountingLedgerLine.account_type == "BankCash", AccountingLedger.is_reversal.is_(False),
                   AccountingLedger.is_reversed.is_(False)).group_by(BankCash.id))
    if as_of:
        stmt = stmt.where(AccountingLedger.posting_date <= as_of)
    if codes is not None:
        stmt = stmt.where(AccountingLedger.project_code.in_(codes))
    rows = []
    for account_no, name, amount in db.session.execute(stmt).all():
        last = (account_no or "")[-4:]
        rows.append({"name": f"{name} (…{last})" if last else name, "amount": float(amount)})
    return rows

"""
Ask Finance: the answers that need more than a list of documents — unpaid invoices, reconciliation,
checks, profit and loss, ledgers, GST, cash flow.

The figures are not worked out again here. They come from the functions behind the report pages
(invoice track, reconcile, posting audit, ledger reports), so an answer and its page always agree.
Each _report returns {cards, findings, columns, rows, totalRows, more}:
    cards     [[label, amount]]            the main figures
    findings  [text]                       what stands out; written by the rules below, not by the AI
    more      [{title, columns, rows}]     further tables
"""
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date

from sqlalchemy import func, or_

from app.extensions import db
from app.models.accounting import AccountingLedger, AccountingLedgerLine
from app.models.bankCash import BankCash
from app.models.bankStatement import BankTransaction, BankTransactionLink
from app.models.billPaymentReceipt import BillPaymentReceiptMaster
from app.models.cc_code import CCCode
from app.models.project import Project
from app.models.purchaseBill import PurchaseBillMaster
from app.models.saleReceipt import SaleReceiptMaster
from app.models.vendor import Vendor
from app.modules.ai.finance_plan import (
    DEFAULT_ROWS, CannotAnswer, compare_periods, fy_start, months_between,
)
from app.modules.finance.accounting import ledger_service as ledgers
from app.modules.finance.invoices import track
from app.modules.finance.invoices.balance import MODEL
from app.modules.finance.invoices.journal_link import DEAD

LEDGER_ROWS = 50
MAX_MONTHS = 12
AGES = ((30, "0 to 30 days"), (60, "31 to 60 days"), (90, "61 to 90 days"), (None, "More than 90 days"))


@dataclass
class Ask:
    plan: dict
    access: object
    user_id: int
    codes: list          # project codes the user may see for this report; None = every project
    parties: list        # vendors / customers named in the question; None = not named
    filters: list        # shown to the user: how the question was read
    notes: list

    @property
    def limit(self):
        return self.plan["limit"] or DEFAULT_ROWS

    def period(self, default="year"):
        """(first, last) asked for; with default "year": this financial year up to today."""
        first, last = self.plan["from"], self.plan["to"]
        if not first and not last and default == "year":
            first, last = fy_start(self.plan["today"]), self.plan["today"]
        self.filters.append(["Date", date_label(first, last)])
        return first, last


def run(ask):
    return RUNNERS[ask.plan["report"]](ask)


# ── small helpers ────────────────────────────────────────────────

def date_label(first, last):
    f, t = (d.strftime("%d-%m-%Y") if d else None for d in (first, last))
    if first and last:
        return f if first == last else f"{f} to {t}"
    return f"From {f}" if first else f"Up to {t}" if last else "All dates"


def rupees(value):
    """₹12,34,567 (Indian commas)"""
    digits = f"{abs(value):.0f}"
    head, tail = digits[:-3], digits[-3:]
    head = re.sub(r"(?<=\d)(?=(\d\d)+$)", ",", head)
    return f"{'-' if value < 0 and digits != '0' else ''}₹{head + ',' if head else ''}{tail}"


def _data(answer):
    body, code = answer
    if code in (400, 403, 404):
        raise CannotAnswer(body.get("message") or "This report is not available.")
    if code != 200:
        raise RuntimeError(f"Ask Finance: a report failed: {body.get('message')}")
    return body["data"]


def _iso(day):
    return day.isoformat() if day else None


def _scopes(codes):
    """What to pass as project_code: one call for everything, or one per project."""
    return [None] if codes is None else codes


def _project_names():
    return dict(db.session.query(Project.project_code, Project.project_name).all())


def _amount_ok(ask, value):
    low, high = ask.plan["amount_min"], ask.plan["amount_max"]
    return (low is None or value >= low) and (high is None or value <= high)


def _amount_label(ask):
    low, high = ask.plan["amount_min"], ask.plan["amount_max"]
    if low is not None or high is not None:
        ask.filters.append(["Amount", f"from {rupees(low)}" if high is None else f"up to {rupees(high)}" if low is None
                            else f"{rupees(low)} to {rupees(high)}"])


def _sorted(ask, rows, key="amount", day=None, default="largest"):
    how = ask.plan["sort"] or default
    if how in ("newest", "oldest") and day:
        return sorted(rows, key=lambda r: r[day] or "", reverse=how == "newest")
    return sorted(rows, key=lambda r: r[key], reverse=how != "smallest")


def _table(ask, columns, rows, limit=None):
    if ask.plan["view"] == "total":
        return {}
    return {"columns": columns, "rows": rows[:limit or ask.limit], "totalRows": len(rows)}


def _share(part, whole):
    return f"{part / whole * 100:.0f}%" if whole else "0%"


# ── comparison of two periods ────────────────────────────────────

def change_rows(names, now, before):
    rows = [{"name": name, "before": round(before.get(k, 0), 2), "now": round(now.get(k, 0), 2)} for k, name in names.items()]
    for r in rows:
        r["change"] = round(r["now"] - r["before"], 2)
    return sorted(rows, key=lambda r: abs(r["change"]), reverse=True)


def _change_text(what, before, now):
    change = now - before
    if abs(change) < 1:
        return f"{what}: no change."
    percent = f" ({abs(change) / abs(before) * 100:.0f}%)" if abs(before) >= 1 else ""
    return f"{what} went {'up' if change > 0 else 'down'} by {rupees(abs(change))}{percent}."


def change_findings(title, label, rows, limit):
    now, before = sum(r["now"] for r in rows), sum(r["before"] for r in rows)
    findings = [_change_text(title, before, now)]
    way = 1 if now >= before else -1
    main = [r for r in rows if r["change"] * way > 1][:3]
    if abs(now - before) >= 1 and main:
        findings.append(f"Biggest reason{'s' if len(main) > 1 else ''}: "
                        + ", ".join(f"{r['name']} ({'+' if way > 0 else '-'}{rupees(abs(r['change']))})" for r in main) + ".")
    return {"cards": [["Before", before], ["Now", now], ["Change", now - before]], "findings": findings,
            "columns": [["name", label, "text"], ["before", "Before", "amount"], ["now", "Now", "amount"], ["change", "Change", "amount"]],
            "rows": rows[:limit], "totalRows": len(rows)}


# ── unpaid invoices ──────────────────────────────────────────────

def _invoice_projects(kind, ask):
    """Projects with an approved invoice, so that empty ones cost nothing."""
    M = MODEL[kind]
    q = db.session.query(M.project_code).filter(M.workflow_status == "Approved").distinct()
    if ask.codes is not None:
        q = q.filter(M.project_code.in_(ask.codes))
    if ask.parties is not None and kind == "purchase":
        q = q.filter(M.vendor_id.in_([p.id for p in ask.parties]))
    return sorted(code for code, in q if code)


def _invoices(kind, ask, first=None, last=None):
    """Rows of the invoice report, all projects together."""
    wanted = None if ask.parties is None else {p.id for p in ask.parties}
    projects, out = _project_names(), []
    for code in _invoice_projects(kind, ask):
        bills, figs, entries = track._load(kind, code, None, first, last)
        for b in bills:
            if wanted is None or figs[b.id]["partyId"] in wanted:
                r = track._row(kind, b, figs[b.id], entries.get(b.id, []), ask.plan["today"])
                out.append({**r, "docType": "PURCHASE_BILL" if kind == "purchase" else "SALE_BILL", "docId": r["id"],
                            "no": r["invoiceNo"], "date": r["invoiceDate"], "party": r["partyName"],
                            "project": projects.get(code) or code, "amount": r["remaining"]})
    return out


UNPAID_COLUMNS = [["no", "Invoice", "link"], ["amount", "Still open", "amount"], ["days", "Days", "number"], ["date", "Date", "date"],
                  ["party", "Party", "text"], ["total", "Invoice total", "amount"], ["project", "Project", "text"]]


def _public(row, columns):
    return {k: row.get(k) for k in ("docType", "docId", "href", *(c[0] for c in columns)) if k in row}


def _unpaid(ask):
    kind = "purchase" if ask.plan["report"] == "unpaid_purchases" else "sale"
    first, last = ask.period(default=None)
    older = ask.plan["older_than_days"]
    if older is not None:
        ask.filters.append(["Older than", f"{older:g} days"])
    _amount_label(ask)
    rows = [r for r in _invoices(kind, ask, first, last) if r["status"] in ("unpaid", "part") and _amount_ok(ask, r["amount"])
            and (older is None or (r["days"] or 0) > older)]
    total = sum(r["amount"] for r in rows)
    out = {"summary": {"count": len(rows), "amount": round(total, 2)}, "findings": []}
    if not rows:
        return out
    ask.notes.append("Days are counted from the invoice date, not from a due date.")

    ages = defaultdict(list)
    for r in rows:
        ages[next(name for top, name in AGES if top is None or (r["days"] or 0) <= top)].append(r["amount"])
    old = ages[AGES[-1][1]]
    if old:
        out["findings"].append(f"{rupees(sum(old))} ({_share(sum(old), total)}) is more than 90 days old, on {len(old)} invoice(s).")
    by_party = defaultdict(list)
    for r in rows:
        by_party[r["party"] or "No party"].append(r["amount"])
    top, most = max(by_party.items(), key=lambda x: sum(x[1]))
    if len(by_party) > 1:
        out["findings"].append(f"The largest share is {top}: {rupees(sum(most))} ({_share(sum(most), total)}).")

    view = ask.plan["view"]
    if view == "by_age":
        return {**out, **_group(ask, "Age", [(name, ages[name]) for _, name in AGES if ages[name]], keep_order=True)}
    if view == "by_party":
        return {**out, **_group(ask, "Party", by_party.items())}
    if view == "by_project":
        groups = defaultdict(list)
        for r in rows:
            groups[r["project"]].append(r["amount"])
        return {**out, **_group(ask, "Project", groups.items())}
    rows = _sorted(ask, rows, day="date", default="oldest")
    return {**out, **_table(ask, UNPAID_COLUMNS, [_public(r, UNPAID_COLUMNS) for r in rows])}


def _group(ask, label, groups, keep_order=False):
    rows = [{"name": name, "count": len(amounts), "amount": round(sum(amounts), 2)} for name, amounts in groups]
    return _table(ask, [["name", label, "text"], ["count", "Invoices", "number"], ["amount", "Amount", "amount"]],
                  rows if keep_order else _sorted(ask, rows))


# ── reconciliation ───────────────────────────────────────────────

def _reconciled(kind, ask):
    """Each party of each project: open on invoices against its ledger balance."""
    wanted = None if ask.parties is None else {p.id for p in ask.parties}
    names, out = _project_names(), []
    for code in _invoice_projects(kind, ask):
        for r in _data(track.reconcile({"type": kind, "projectCode": code}))["rows"]:
            if wanted is None or r["partyId"] in wanted:
                out.append({**r, "name": r["partyName"], "project": names.get(code) or code})
    return out


SOURCE_DOC_TYPES = {"purchase_bill": "PURCHASE_BILL", "sale_bill": "SALE_BILL", "bill_payment": "BILL_PAYMENT",
                    "sale_receipt_billing": "SALE_RECEIPT_BILLING", "journal_entry": "JOURNAL", "debit_note": "DEBIT_NOTE",
                    "credit_note": "CREDIT_NOTE", "contra_entry": "CONTRA_ENTRY", "petty_cash_docket": "PETTY_CASH_VOUCHER"}


def _why(d):
    if d["booked"] and not d["onInvoice"]:
        return "In the ledger, but not on any invoice"
    if d["onInvoice"] and not d["booked"]:
        return "On an invoice, but not in the ledger"
    return "Amount in the ledger is different"


def _reconcile(ask):
    kind = "purchase" if ask.plan["report"] == "reconcile_vendors" else "sale"
    if ask.plan["from"] or ask.plan["to"]:
        ask.notes.append("Reconciliation always covers all dates, so the period is not used.")
    _amount_label(ask)
    every = _reconciled(kind, ask)
    wrong = [r for r in every if abs(r["difference"]) >= 0.01 and _amount_ok(ask, abs(r["difference"]))]
    invoices, ledger = sum(r["expected"] for r in every), sum(r["ledger"] for r in every)
    cards = [["Open on invoices", invoices], ["Ledger balance", ledger], ["Difference", ledger - invoices]]
    if not every:
        return {"findings": ["There are no approved invoices to reconcile here."]}
    who = "vendor" if kind == "purchase" else "customer"
    if not wrong:
        return {"cards": cards, "findings": [f"All matched: {len(every)} {who} account(s) agree with the ledger."
                                             if ask.plan["amount_min"] is None and ask.plan["amount_max"] is None
                                             else "No difference of that amount."]}
    wrong.sort(key=lambda r: abs(r["difference"]), reverse=True)
    findings = [f"{len(every) - len([r for r in every if abs(r['difference']) >= 0.01])} of {len(every)} {who} accounts match (counted per project). "
                f"{len(wrong)} do not.",
                f"The largest difference is {wrong[0]['name']}: {rupees(wrong[0]['difference'])}."]
    causes = defaultdict(list)
    details = []
    for r in wrong:
        for d in r["differences"]:
            causes[_why(d)].append(d["amount"])
            details.append({"docType": SOURCE_DOC_TYPES.get(d["source"]), "docId": d["docId"], "no": d["docNo"], "date": d["date"],
                            "party": r["name"], "amount": d["amount"], "reason": _why(d)})
    findings += [f"{why}: {len(a)} document(s), {rupees(sum(a))}." for why, a in causes.items()]
    details.sort(key=lambda d: abs(d["amount"]), reverse=True)
    out = {"cards": cards, "findings": findings,
           **_table(ask, [["name", "Party", "text"], ["expected", "On invoices", "amount"], ["ledger", "In ledger", "amount"],
                          ["difference", "Difference", "amount"], ["project", "Project", "text"]],
                    [{k: r[k] for k in ("name", "expected", "ledger", "difference", "project")} for r in wrong])}
    if ask.plan["view"] != "total" and details:
        out["more"] = [{"title": "Documents that make the difference",
                        "columns": [["no", "Number", "link"], ["amount", "Amount", "amount"], ["reason", "Reason", "text"],
                                    ["date", "Date", "date"], ["party", "Party", "text"]],
                        "rows": details[:LEDGER_ROWS], "totalRows": len(details)}]
    return out


GSTIN = re.compile(r"\d{2}[A-Z]{5}\d{4}[A-Z][0-9A-Z]Z[0-9A-Z]")
GST_TYPES = ("IGST", "CGST", "SGST")
GST_RESULT = ("Not in ledger", "Different", "No bill", "Matched")  # the order they are listed in


def _gst_documents(kind, codes):
    """{(ledger source, id): row} of every approved document that should be on the GST accounts:
    bills add GST, their debit / credit notes take it back."""
    from sqlalchemy.orm import joinedload, selectinload
    from app.models.creditNote import CreditNoteMaster
    from app.models.debitNote import DebitNoteMaster
    from app.models.saleBill import SaleBillMaster, SaleBillSource
    from app.models.brrMaster import BrrMaster
    from app.modules.finance.accounting.perpetual_inventory_config import PB_NO_VENDOR_PAYABLE_CATEGORIES
    B, S = PurchaseBillMaster, SaleBillMaster
    if kind == "purchase":
        N = DebitNoteMaster
        bills = (B.query.options(joinedload(B.vendor), selectinload(B.gst_lines)).outerjoin(BrrMaster, BrrMaster.id == B.brr_id)
                 .filter(func.trim(func.coalesce(BrrMaster.order_category, "")).notin_(PB_NO_VENDOR_PAYABLE_CATEGORIES)))  # never posted
        sources = ((B, bills, "purchase_bill", "PURCHASE_BILL", "purchase_bill_no", "processing_date", 1),
                   (N, N.query.options(joinedload(N.vendor), selectinload(N.gst_lines)), "debit_note", "DEBIT_NOTE", "debit_note_no", "entry_date", -1))
    else:
        N = CreditNoteMaster
        bills = S.query.options(joinedload(S.og_so), selectinload(S.sources).joinedload(SaleBillSource.og_so), selectinload(S.gst_lines))
        sources = ((S, bills, "sale_bill", "SALE_BILL", "sale_bill_no", "invoice_date", 1),
                   (N, N.query.options(joinedload(N.vendor), selectinload(N.gst_lines)), "credit_note", "CREDIT_NOTE", "credit_note_no", "entry_date", -1))
    out = {}
    for M, q, source, doc_type, no, day, sign in sources:
        q = q.filter(M.workflow_status == "Approved", func.coalesce(M.status, "Active") == "Active")
        if hasattr(M, "mode"):
            q = q.filter(~func.coalesce(M.mode, "").ilike("%proforma%"))
        if codes is not None:
            q = q.filter(M.project_code.in_(codes))
        for d in q:
            tax = dict.fromkeys(GST_TYPES, 0.0)
            for g in d.gst_lines:
                if g.is_selected and g.gst_type in tax:
                    tax[g.gst_type] += sign * float(g.gst_amount or 0)
            if M is S:
                party = next((o.debtor for o in [d.og_so, *(x.og_so for x in d.sources)] if o and o.debtor), None)
            else:
                party = d.vendor
            out[source, d.id] = {
                "docType": doc_type, "docId": d.id, "no": getattr(d, no), "day": getattr(d, day), "code": d.project_code,
                "billNo": getattr(d, "vendor_bill_no", None), "partyId": party.id if party else None,
                "party": party.ledger_name if party else None, "gstin": ((party.gstin if party else None) or "").strip().upper(),
                "tax": tax, "basic": sign * float(d.basic_amount or 0), "header": sign * float(d.gst_amount or 0)}
    return out


def _gst_booked(kind, codes):
    """{(ledger source, id): {tax, no, day, code}}: what stands on the input / output GST accounts."""
    A, L = AccountingLedger, AccountingLedgerLine
    wanted = "Input" if kind == "purchase" else "Output"
    accounts = {i: t for i, (direction, t) in ledgers._gst_ccs().items() if direction == wanted}
    plus = "Dr" if kind == "purchase" else "Cr"
    q = (db.session.query(A.source_type, A.source_id, L.cc_id, func.min(A.voucher_no), func.min(A.posting_date), func.min(A.project_code),
                          func.sum(db.case((L.dr_cr == plus, L.amount), else_=-L.amount)))
         .join(A, A.id == L.posting_id)
         .filter(L.account_type == "CC", L.cc_id.in_(list(accounts)), A.is_reversal.is_(False), A.is_reversed.is_(False))
         .group_by(A.source_type, A.source_id, L.cc_id))
    if codes is not None:
        q = q.filter(A.project_code.in_(codes))
    out = {}
    for source, source_id, cc_id, no, day, code, amount in q:
        row = out.setdefault((source, source_id), {"tax": defaultdict(float), "no": no, "day": day, "code": code})
        row["tax"][accounts[cc_id]] += float(amount or 0)
    return out, bool(accounts)


def _gst_reconcile(ask):
    """GST of each bill against the GST its posting put on the GST accounts."""
    kind = "purchase" if ask.plan["report"] == "gst_reconcile_purchases" else "sale"
    bill_word = "purchase bill" if kind == "purchase" else "sales invoice"
    first, last = ask.period()
    _amount_label(ask)
    docs = _gst_documents(kind, ask.codes)
    booked, has_accounts = _gst_booked(kind, ask.codes)
    if not has_accounts:
        return {"findings": [f"No account is marked as {'input' if kind == 'purchase' else 'output'} GST in the CC Code master, so there is nothing to match with."]}
    wanted = None if ask.parties is None else {p.id for p in ask.parties}
    names, rows = _project_names(), []
    for key in {*docs, *booked}:
        d, b = docs.get(key), booked.get(key)
        day = (d or b)["day"]
        if (first and day < first) or (last and day > last) or (wanted is not None and (d is None or d["partyId"] not in wanted)):
            continue
        tax, ledger = d["tax"] if d else {}, b["tax"] if b else {}
        gst, held = round(sum(tax.values()), 2), round(sum(ledger.values()), 2)
        if not gst and not held and not any(round(v, 2) for v in ledger.values()):
            continue  # no GST on it at all
        same = all(abs(tax.get(t, 0) - ledger.get(t, 0)) < 0.01 for t in {*tax, *ledger})
        result = "No bill" if d is None else "Matched" if same else "Not in ledger" if b is None else "Different"
        row = {"no": (d or b)["no"], "result": result, "gst": gst, "ledger": held, "difference": round(held - gst, 2),
               "date": _iso(day), "project": names.get((d or b)["code"]) or (d or b)["code"],
               **{t.lower(): round(tax.get(t, 0), 2) for t in GST_TYPES}}
        if d:
            row.update({k: d[k] for k in ("docType", "docId", "billNo", "party", "gstin", "basic", "header")})
        else:
            row.update(docType=SOURCE_DOC_TYPES.get(key[0]), docId=key[1], party=ledgers.SOURCE_TYPE_LABELS.get(key[0], key[0]))
        if _amount_ok(ask, abs(gst) or abs(held)):
            rows.append(row)
    if not rows:
        return {"findings": [f"No {bill_word} has GST in this period."]}

    total, ledger = sum(r["gst"] for r in rows), sum(r["ledger"] for r in rows)
    by_result = defaultdict(list)
    for r in rows:
        by_result[r["result"]].append(r)
    bills = [r for r in rows if r["result"] != "No bill"]
    findings = [f"{len(by_result['Matched'])} of {len(bills)} documents with GST match the ledger."]
    for result, text in (("Not in ledger", "GST is on the document, but not in the ledger"),
                         ("Different", "GST amount or type in the ledger is different"),
                         ("No bill", f"GST is in the ledger, but not from a {bill_word} or its note (for example a journal)")):
        if by_result[result]:
            findings.append(f"{text}: {len(by_result[result])} document(s), {rupees(sum(r['difference'] for r in by_result[result]))}.")
    wrong_total = [r for r in bills if abs(r["header"] - r["gst"]) >= 0.01]
    if wrong_total:
        findings.append(f"The GST total does not agree with the IGST / CGST / SGST lines on {len(wrong_total)} document(s): "
                        f"{', '.join(r['no'] for r in wrong_total[:5])}.")
    no_gstin = [r for r in bills if r["gst"] > 0 and not GSTIN.fullmatch(r["gstin"])]
    if no_gstin:
        findings.append(f"{len(no_gstin)} document(s) with {rupees(sum(r['gst'] for r in no_gstin))} GST have no valid GSTIN in the "
                        f"{'vendor' if kind == 'purchase' else 'customer'} master.")
    if kind == "purchase":
        ask.notes.append("This matches your bills with your own ledger. To check the GST portal too, use the “Match GSTR-2B file” button.")
    out = {"cards": [["GST on documents", total], ["GST in ledger", ledger], ["Difference", ledger - total]], "findings": findings}

    figures = [["gst", "GST on bills", "amount"], ["ledger", "In ledger", "amount"], ["difference", "Difference", "amount"]]
    if ask.plan["view"] in ("by_party", "by_month", "by_project"):
        label, type_, key = {"by_party": ("Party", "text", lambda r: r["party"] or "No party"), "by_month": ("Month", "month", lambda r: r["date"][:7]),
                             "by_project": ("Project", "text", lambda r: r["project"] or "No project")}[ask.plan["view"]]
        groups = {}
        for r in rows:
            g = groups.setdefault(key(r), {"name": key(r), "count": 0, "gst": 0.0, "ledger": 0.0, "difference": 0.0})
            g["count"] += 1
            for k in ("gst", "ledger", "difference"):
                g[k] = round(g[k] + r[k], 2)
        lines = sorted(groups.values(), key=lambda g: g["name"]) if type_ == "month" else _sorted(ask, list(groups.values()), key="gst")
        return {**out, **_table(ask, [["name", label, type_], ["count", "Documents", "number"], *figures], lines, ask.plan["limit"] or 100)}
    rows = _sorted(ask, rows, key="gst", day="date", default="newest")
    rows.sort(key=lambda r: GST_RESULT.index(r["result"]))  # what needs work comes first
    columns = [["no", "Number", "link"], ["result", "Result", "text"], *figures, ["party", "Party", "text"], ["gstin", "GSTIN", "text"],
               *([["billNo", "Vendor bill", "text"]] if kind == "purchase" else []), ["date", "Date", "date"], ["basic", "Basic", "amount"],
               ["igst", "IGST", "amount"], ["cgst", "CGST", "amount"], ["sgst", "SGST", "amount"], ["project", "Project", "text"]]
    return {**out, **_table(ask, columns, [_public(r, columns) for r in rows], ask.plan["limit"] or 100)}


def _party_position(ask):
    if not ask.parties:
        raise CannotAnswer("Please name the vendor or customer.")
    if len(ask.parties) > 5:
        raise CannotAnswer(f"{len(ask.parties)} parties have that name. Please write the full name.")
    own = ask.codes
    rows, unpaid, findings = [], [], []
    for kind, page, label in (("purchase", "purchases", "Purchases"), ("sale", "sale", "Sales")):
        mine = ask.access.projects_for_pages((page,))
        if mine == []:
            continue
        side = Ask(ask.plan, ask.access, ask.user_id, mine if own is None else own if mine is None else [c for c in own if c in mine],
                   ask.parties, ask.filters, ask.notes)
        invoices = _invoices(kind, side)
        if not invoices:
            continue
        match = _reconciled(kind, side)
        row = {"name": label, "count": len(invoices), **{k: round(sum(r[k] for r in invoices), 2)
                                                         for k in ("total", "paid", "adjusted", "waiting", "remaining")},
               "ledger": round(sum(r["ledger"] for r in match), 2), "difference": round(sum(r["difference"] for r in match), 2)}
        rows.append(row)
        still = [r for r in invoices if r["status"] in ("unpaid", "part")]
        unpaid += still
        findings.append(f"{label}: {rupees(row['remaining'])} still to {'pay' if kind == 'purchase' else 'receive'} on {len(still)} invoice(s)."
                        if still else f"{label}: every invoice is settled.")
        if still:
            oldest = max(still, key=lambda r: r["days"] or 0)
            findings.append(f"The oldest open one is {oldest['no']}, {oldest['days']} days old.")
        findings.append("The invoices agree with the ledger." if abs(row["difference"]) < 0.01 else
                        f"The ledger differs from the invoices by {rupees(row['difference'])}. Ask to reconcile this party to see why.")
    if not rows:
        return {"findings": ["No approved invoices were found for this party."]}
    unpaid.sort(key=lambda r: r["date"] or "")
    labels = (("count", "Invoices", "number"), ("total", "Billed", "amount"), ("paid", "Paid / received", "amount"),
              ("adjusted", "Adjusted", "amount"), ("waiting", "Waiting for approval", "amount"), ("remaining", "Still open", "amount"),
              ("ledger", "Ledger balance", "amount"), ("difference", "Difference", "amount"))
    out = {"findings": findings, "columns": [["name", "", "text"], *map(list, labels)], "rows": rows, "totalRows": len(rows)}
    if len(rows) == 1:
        out.update(cards=[["Billed", rows[0]["total"]], ["Paid and adjusted", rows[0]["paid"] + rows[0]["adjusted"]],
                          ["Still open", rows[0]["remaining"]]])
    if unpaid and ask.plan["view"] != "total":
        out["more"] = [{"title": "Open invoices", "columns": UNPAID_COLUMNS,
                        "rows": [_public(r, UNPAID_COLUMNS) for r in unpaid[:ask.limit]], "totalRows": len(unpaid)}]
    return out


def _bank_reconciliation(ask):
    """Both ways: statement lines without an ERP entry, and ERP entries without a statement line."""
    from app.modules.finance.bank_statement.service import _allowed_account_ids, _line_amount_sql, _mapped_sql
    T = BankTransaction
    accounts = _allowed_account_ids(ask.user_id, "VIEW")
    first, last = ask.period(default=None)
    _amount_label(ask)
    amount, mapped = _line_amount_sql(), _mapped_sql()
    where = [x for x in (T.transaction_date >= first if first else None, T.transaction_date <= last if last else None) if x is not None]
    if accounts is not None:
        where.append(T.bank_account_id.in_(accounts))
    if ask.plan["project"]:
        where.append(T.site_code.in_(ask.codes or []))
    # only what the statement covers can be missing in it
    covered = {a: (lo, hi) for a, lo, hi in db.session.query(T.bank_account_id, func.min(T.transaction_date), func.max(T.transaction_date))
               .filter(*([T.bank_account_id.in_(accounts)] if accounts is not None else [])).group_by(T.bank_account_id)}
    if not covered:
        return {"findings": ["No bank statement is imported yet for the bank accounts you can see."]}

    lines = [(t, float(a), float(m)) for t, a, m in db.session.query(T, amount, mapped).filter(*where)]
    lines = [x for x in lines if _amount_ok(ask, x[1])]
    open_lines = [x for x in lines if x[2] < x[1] - 0.004]
    banks = {b.id: b.bank_name or b.bank_holder_name or b.bank_code for b in BankCash.query.filter(BankCash.id.in_(list(covered)))}
    rows = [{"date": _iso(t.transaction_date), "amount": round(a - m, 2), "way": "Out" if t.transaction_type == "DR" else "In",
             "party": t.by_dr if t.transaction_type == "DR" and t.by_dr else t.to_cr or t.by_dr or t.description, "bank": banks.get(t.bank_account_id),
             "ref": t.reference_number} for t, a, m in open_lines]
    missing = _not_in_statement(ask, covered, banks, first, last)
    left_out, left_in = (sum(r["amount"] for r in rows if r["way"] == w) for w in ("Out", "In"))
    findings = [f"{len(lines) - len(open_lines)} of {len(lines)} bank statement lines are matched with the ERP."]
    if rows:
        findings.append(f"{len(rows)} lines still need an ERP entry: {rupees(left_out)} went out and {rupees(left_in)} came in.")
    findings.append(f"{len(missing)} approved ERP payments / receipts are not in the bank statement: {rupees(sum(r['amount'] for r in missing))}."
                    if missing else "Every approved ERP payment and receipt of those days is in the bank statement.")
    out = {"cards": [["Lines to match: money out", left_out], ["Lines to match: money in", left_in],
                     ["ERP entries not in bank", sum(r["amount"] for r in missing)]], "findings": findings,
           **_table(ask, [["date", "Date", "date"], ["amount", "Left to match", "amount"], ["way", "In / out", "text"],
                          ["party", "Bank says", "text"], ["ref", "Reference", "text"], ["bank", "Bank", "text"]],
                    _sorted(ask, rows, day="date"))}
    if missing and ask.plan["view"] != "total":
        missing.sort(key=lambda r: r["amount"], reverse=True)
        out["more"] = [{"title": "In the ERP, but not in the bank statement",
                        "columns": [["no", "Number", "link"], ["amount", "Amount", "amount"], ["date", "Date", "date"],
                                    ["kind", "Type", "text"], ["bank", "Bank", "text"]],
                        "rows": missing[:ask.limit], "totalRows": len(missing)}]
    return out


def _not_in_statement(ask, covered, banks, first, last):
    L, out = BankTransactionLink, []
    P, R = BillPaymentReceiptMaster, SaleReceiptMaster
    for M, doc_type, kind, no, day, amount, link, page, extra in (
            (P, "BILL_PAYMENT", "Payment", P.receipt_no, P.payment_date, P.total_invoice_amount, L.payment_id, "payment",
             [P.workflow_status == "Approved"]),
            (R, "SALE_RECEIPT", "Receipt", R.receipt_no, R.entry_date, R.total_amount, L.receipt_id, "receipt", [])):
        codes = ask.access.projects_for_pages((page,))
        if ask.plan["project"]:
            codes = ask.codes if codes is None else [c for c in ask.codes or [] if c in codes]
        q = (db.session.query(M.id, no, day, amount, M.bank_ac_id)
             .filter(M.payment_mode == "Bank", M.bank_ac_id.in_(list(covered)), ~db.exists().where(link == M.id), *extra))
        if codes is not None:
            q = q.filter(M.project_code.in_(codes))
        for i, number, d, a, bank in q:
            lo, hi = covered[bank]
            if max(lo, first or lo) <= d <= min(hi, last or hi) and _amount_ok(ask, float(a or 0)):
                out.append({"docType": doc_type, "docId": i, "no": number, "date": _iso(d), "amount": float(a or 0),
                            "kind": kind, "bank": banks.get(bank)})
    return out


# ── checks ───────────────────────────────────────────────────────

def duplicate_groups(codes=None, vendor_ids=None, ok=lambda day, amount: True):
    """[(reason, [bills])]: same vendor and same bill number in one financial year (sure sign), or same
    vendor, date and amount."""
    B = PurchaseBillMaster
    q = (db.session.query(B.id, B.purchase_bill_no, B.vendor_bill_no, func.coalesce(B.vendor_bill_date, B.processing_date),
                          B.vendor_id, Vendor.ledger_name, B.project_code, B.total_invoice_amount, B.workflow_status)
         .join(Vendor, Vendor.id == B.vendor_id)
         .filter(B.workflow_status.notin_(DEAD), func.coalesce(B.status, "Active") == "Active",
                 ~func.coalesce(B.mode, "").ilike("%proforma%")))
    if codes is not None:
        q = q.filter(B.project_code.in_(codes))
    if vendor_ids is not None:
        q = q.filter(B.vendor_id.in_(vendor_ids))
    names, same_no, same_amount = _project_names(), defaultdict(list), defaultdict(list)
    for i, no, bill_no, day, vendor_id, vendor, project, total, status in q:
        if not ok(day, float(total or 0)):
            continue
        row = {"docType": "PURCHASE_BILL", "docId": i, "no": no, "billNo": bill_no, "date": _iso(day), "party": vendor,
               "amount": float(total or 0), "status": status, "project": names.get(project) or project, "code": project}
        plain = re.sub(r"[^A-Z0-9]", "", (bill_no or "").upper()).lstrip("0")
        if plain:
            same_no[vendor_id, plain, fy_start(day)].append(row)
        if total:
            same_amount[vendor_id, day, total].append(row)
    out, seen = [], set()
    for reason, found in (("Same bill number", same_no), ("Same date and amount", same_amount)):
        for group in found.values():
            fresh = sorted((r for r in group if r["docId"] not in seen), key=lambda r: r["docId"])
            if len(fresh) > 1:
                seen.update(r["docId"] for r in fresh)
                out.append((reason, fresh))
    return out


def _duplicates(ask):
    first, last = ask.period(default=None)
    _amount_label(ask)
    groups = duplicate_groups(ask.codes, None if ask.parties is None else [p.id for p in ask.parties],
                              lambda day, amount: not ((first and day < first) or (last and day > last)) and _amount_ok(ask, amount))
    if not groups:
        return {"findings": ["No purchase bill looks like it was entered twice."]}
    rows = [{**r, "reason": reason} for reason, group in groups for r in group]
    extra = sum(sum(sorted(r["amount"] for r in group)[:-1]) for _, group in groups)
    return {"summary": {"count": len(rows), "amount": round(sum(r["amount"] for r in rows), 2)},
            "findings": [f"{len(groups)} group(s) of bills look alike. If they are duplicates, about {rupees(extra)} is counted twice.",
                         "Please open and compare them: two real bills can also have the same date and amount."],
            **_table(ask, [["no", "ERP number", "link"], ["billNo", "Vendor bill", "text"], ["amount", "Amount", "amount"],
                           ["reason", "Why", "text"], ["date", "Date", "date"], ["party", "Party", "text"], ["project", "Project", "text"],
                           ["status", "Status", "text"]], rows, ask.plan["limit"] or LEDGER_ROWS)}


def _books_check(ask):
    from app.modules.finance.accounting.audit_service import get_posting_audit
    words = {"error": "Wrong", "warn": "Look at it"}
    names, rows, good = _project_names(), [], 0
    for code in _scopes(ask.codes):
        for c in _data(get_posting_audit({"project_code": code}))["checks"]:
            if c["status"] not in words:
                good += 1
                continue
            value = c["value"].get("difference") if isinstance(c["value"], dict) else None
            rows.append({"result": words[c["status"]], "check": c["title"], "count": c["detailCount"] or None,
                         "value": value if not c["detailCount"] else None,
                         "hint": c["hint"], "project": (names.get(code) or code) if code else "All"})
    rows.sort(key=lambda r: r["result"] != "Wrong")
    wrong = sum(r["result"] == "Wrong" for r in rows)
    findings = [f"{good} checks are fine, {wrong} found something wrong and {len(rows) - wrong} should be looked at."
                if rows else f"All {good} checks are fine."]
    return {"findings": findings, "rows": rows, "totalRows": len(rows), "columns": [
        ["result", "Result", "text"], ["check", "Check", "long"], ["count", "Entries", "number"], ["value", "Difference", "amount"],
        ["hint", "What it means", "long"], ["project", "Project", "text"]] if rows else []}


# ── profit and loss ──────────────────────────────────────────────

def _flat(nodes, group=None):
    for n in nodes:
        name = group or n.get("groupName") or n.get("subGroupName") or ""
        for a in n.get("accounts") or ():
            yield name, a
        yield from _flat(n.get("subGroups") or (), name)


def _pl(codes, first, last):
    """{income, expense, accounts: {(side, code, name): [group, amount]}} of these projects together."""
    out = {"income": 0.0, "expense": 0.0, "accounts": {}}
    for code in _scopes(codes):
        d = _data(ledgers.get_profit_loss({"from_date": _iso(first), "to_date": _iso(last), "project_code": code}))
        out["income"] += d["totalIncome"]
        out["expense"] += d["totalExpense"]
        for side in ("income", "expense"):
            for group, a in _flat(d[side]):
                if a["net"]:
                    slot = out["accounts"].setdefault((side, a["ccCode"], a["ccName"]), [group, 0.0])
                    slot[1] += a["net"]
    return out


def _pl_projects(ask, first, last):
    """Projects with postings in the period."""
    A = AccountingLedger
    q = db.session.query(A.project_code).filter(A.project_code.isnot(None)).distinct()
    q = q.filter(*[x for x in (A.posting_date >= first if first else None, A.posting_date <= last if last else None) if x is not None])
    return [c for c, in q.order_by(A.project_code) if ask.codes is None or c in ask.codes]


def _months(ask, first, last):
    first = first or fy_start(last)
    last = min(last or ask.plan["today"], ask.plan["today"])
    months = months_between(first, last)
    if len(months) > MAX_MONTHS:
        raise CannotAnswer(f"Please ask for at most {MAX_MONTHS} months at a time.")
    return months


def _slices(ask, first, last):
    """[(name, project codes, first, last)] for by_month / by_project."""
    if ask.plan["view"] == "by_month":
        return [(f"{a:%Y-%m}", ask.codes, a, b) for a, b in _months(ask, first, last)]
    names = _project_names()
    return [(names.get(c) or c, [c], first, last) for c in _pl_projects(ask, first, last)]


def _profit_loss(ask):
    view = ask.plan["view"]
    if view == "compare":
        now, before = compare_periods(ask.plan)
        ask.filters += [["Now", date_label(*now)], ["Before", date_label(*before)]]
        new, old = _pl(ask.codes, *now), _pl(ask.codes, *before)
        profit_now, profit_before = new["income"] - new["expense"], old["income"] - old["expense"]
        keys = {*new["accounts"], *old["accounts"]}
        sign = {"income": 1, "expense": -1}  # shown by its effect on profit
        rows = change_rows({k: f"{k[2]} ({k[0]})" for k in keys},
                           {k: v[1] * sign[k[0]] for k, v in new["accounts"].items()},
                           {k: v[1] * sign[k[0]] for k, v in old["accounts"].items()})
        out = change_findings("Profit", "Account", rows, ask.limit)
        out["cards"] = [["Profit before", profit_before], ["Profit now", profit_now], ["Change", profit_now - profit_before]]
        out["findings"] = [_change_text("Profit", profit_before, profit_now), _change_text("Income", old["income"], new["income"]),
                           _change_text("Expense", old["expense"], new["expense"]), *out["findings"][1:]]
        ask.notes.append("Expenses are shown with a minus sign, because they lower the profit.")
        return out

    first, last = ask.period()
    pl = _pl(ask.codes, first, last)
    profit = pl["income"] - pl["expense"]
    out = {"cards": [["Income", pl["income"]], ["Expense", pl["expense"]], ["Profit" if profit >= 0 else "Loss", abs(profit)]], "findings": []}
    if pl["income"] > 0:
        out["findings"].append(f"{'Profit' if profit >= 0 else 'Loss'} is {_share(abs(profit), pl['income'])} of income.")
    if view in ("by_month", "by_project"):
        rows = []
        for name, codes, a, b in _slices(ask, first, last):
            p = _pl(codes, a, b)
            rows.append({"name": name, "income": round(p["income"], 2), "expense": round(p["expense"], 2),
                         "amount": round(p["income"] - p["expense"], 2)})
        if view == "by_project" and ask.codes is None:  # postings that name no project
            rest = {"income": pl["income"] - sum(r["income"] for r in rows), "expense": pl["expense"] - sum(r["expense"] for r in rows)}
            if any(abs(v) >= 1 for v in rest.values()):
                rows.append({"name": "No project", "income": round(rest["income"], 2), "expense": round(rest["expense"], 2),
                             "amount": round(rest["income"] - rest["expense"], 2)})
        bad = [r for r in rows if r["amount"] < 0]
        if bad and view == "by_project":
            bad.sort(key=lambda r: r["amount"])
            out["findings"].append(f"{len(bad)} of {len(rows)} projects are in loss. The largest is {bad[0]['name']}: {rupees(-bad[0]['amount'])}.")
        elif view == "by_project":
            out["findings"].append("No project is in loss in this period.")
        elif bad:
            out["findings"].append(f"{len(bad)} of {len(rows)} months are in loss.")
        if view == "by_project" or ask.plan["sort"] in ("largest", "smallest"):
            rows = _sorted(ask, rows)
        return {**out, **_table(ask, [["name", *(("Month", "month") if view == "by_month" else ("Project", "text"))],
                                      ["income", "Income", "amount"], ["expense", "Expense", "amount"], ["amount", "Profit", "amount"]],
                                rows, 100)}
    costs = sorted(((v[1], k[2]) for k, v in pl["accounts"].items() if k[0] == "expense"), reverse=True)
    if costs and pl["expense"] > 0:
        out["findings"].append("Largest expenses: " + ", ".join(f"{n} ({rupees(a)})" for a, n in costs[:3]) + ".")
    rows = [{"side": k[0].title(), "name": k[2], "group": v[0], "amount": round(v[1], 2)} for k, v in pl["accounts"].items()]
    rows.sort(key=lambda r: (r["side"] != "Income", -r["amount"]))
    return {**out, **_table(ask, [["side", "Type", "text"], ["name", "Account", "text"], ["amount", "Amount", "amount"],
                                  ["group", "Group", "text"]], rows, ask.plan["limit"] or 100)}


def _expenses(ask):
    wanted = (ask.plan["account"] or "").lower().split()
    if wanted:
        ask.filters.append(["Account", ask.plan["account"]])
    _amount_label(ask)

    def spent(codes, first, last):
        return {k: v for k, v in _pl(codes, first, last)["accounts"].items()
                if k[0] == "expense" and all(w in f"{k[1]} {k[2]}".lower() for w in wanted)}

    if ask.plan["view"] == "compare":
        now, before = compare_periods(ask.plan)
        ask.filters += [["Now", date_label(*now)], ["Before", date_label(*before)]]
        new, old = spent(ask.codes, *now), spent(ask.codes, *before)
        rows = change_rows({k: k[2] for k in {*new, *old}}, {k: v[1] for k, v in new.items()}, {k: v[1] for k, v in old.items()})
        return change_findings("Expense", "Account", rows, ask.limit)

    first, last = ask.period()
    found = {k: v for k, v in spent(ask.codes, first, last).items() if _amount_ok(ask, v[1])}
    if wanted and not found:
        return {"findings": [f"No expense is booked on an account named “{ask.plan['account']}” in this period."]}
    total = sum(v[1] for v in found.values())
    out = {"cards": [["Total spent", total]], "findings": []}
    if ask.plan["view"] in ("by_month", "by_project"):
        rows = [{"name": name, "amount": round(sum(v[1] for v in spent(codes, a, b).values()), 2)}
                for name, codes, a, b in _slices(ask, first, last)]
        month = ask.plan["view"] == "by_month"
        if not month or ask.plan["sort"] in ("largest", "smallest"):
            rows = _sorted(ask, rows)
        return {**out, **_table(ask, [["name", *(("Month", "month") if month else ("Project", "text"))], ["amount", "Amount", "amount"]], rows, 100)}
    rows = _sorted(ask, [{"name": k[2], "code": k[1], "group": v[0], "amount": round(v[1], 2)} for k, v in found.items()])
    if len(rows) > 3 and total > 0:
        out["findings"].append(f"The top 3 accounts are {_share(sum(r['amount'] for r in rows[:3]), total)} of it.")
    return {**out, **_table(ask, [["name", "Account", "text"], ["amount", "Amount", "amount"], ["group", "Group", "text"], ["code", "Code", "text"]], rows)}


# ── position and ledgers ─────────────────────────────────────────

def _balance_sheet(ask):
    as_of = ask.plan["to"] or ask.plan["today"]
    ask.filters.append(["Date", date_label(None, as_of)])
    totals, lines = defaultdict(float), defaultdict(float)
    for code in _scopes(ask.codes):
        d = _data(ledgers.get_balance_sheet_report({"as_of_date": _iso(as_of), "project_code": code}))
        totals["assets"] += d["totalAssets"]
        totals["liabilities"] += d["totalLiabilities"]
        for side, word in (("Assets", "asset"), ("Liabilities", "liability")):
            for g in d[f"{word}Groups"]:
                lines[side, g["groupName"]] += g["total"]
            for r in [*d[f"vendor{side}"], *d[f"bank{side}"]]:
                lines[side, r["name"]] += r["balance"]
        if d["plAccount"]:
            lines["Liabilities", d["plAccount"]["name"]] += d["plAccount"]["balance"]
    gap = round(totals["assets"] - totals["liabilities"], 2)
    rows = [{"side": s, "name": n, "amount": round(a, 2)} for (s, n), a in lines.items() if round(a, 2)]
    rows.sort(key=lambda r: (r["side"], -r["amount"]))
    return {"cards": [["Total assets", totals["assets"]], ["Total liabilities", totals["liabilities"]], ["Difference", gap]],
            "findings": ["The balance sheet is balanced." if abs(gap) < 0.01 else
                         f"It is not balanced: the difference is {rupees(gap)}. Ask “are the books correct?” to see why."],
            **_table(ask, [["side", "Side", "text"], ["name", "Group", "text"], ["amount", "Amount", "amount"]], rows, 100)}


def _trial_balance(ask):
    first, last = ask.period()
    wanted = (ask.plan["account"] or "").lower().split()
    if wanted:
        ask.filters.append(["Account", ask.plan["account"]])
    net, names = defaultdict(float), {}
    for code in _scopes(ask.codes):
        for r in _data(ledgers.get_trial_balance({"from_date": _iso(first), "to_date": _iso(last), "project_code": code}))["rows"]:
            key = r["accountType"], r["accountId"], r["accountName"]
            net[key] += r["closingDebit"] - r["closingCredit"]
            names[key] = r["accountName"], r["groupName"]
    rows = [{"name": names[k][0], "group": names[k][1], "debit": round(max(v, 0), 2), "credit": round(max(-v, 0), 2)}
            for k, v in net.items() if round(v, 2)]
    debit, credit = sum(r["debit"] for r in rows), sum(r["credit"] for r in rows)
    findings = []
    if not wanted:
        findings = ["Debit and credit agree." if abs(debit - credit) < 0.01 else f"Debit and credit differ by {rupees(debit - credit)}."]
    rows = sorted((r for r in rows if all(w in (r["name"] or "").lower() for w in wanted)), key=lambda r: -(r["debit"] + r["credit"]))
    return {"cards": [["Debit", sum(r["debit"] for r in rows)], ["Credit", sum(r["credit"] for r in rows)]], "findings": findings,
            **_table(ask, [["name", "Account", "text"], ["debit", "Debit", "amount"], ["credit", "Credit", "amount"], ["group", "Group", "text"]], rows)}


def _gst(ask):
    first, last = ask.period()
    given, taken = defaultdict(float), defaultdict(float)
    for code in _scopes(ask.codes):
        d = _data(ledgers.get_gst_summary({"from_date": _iso(first), "to_date": _iso(last), "project_code": code}))
        for box, side in ((given, d["input"]), (taken, d["output"])):
            for kind, a in side.items():
                box[kind] += a
    out, credit = sum(taken.values()), sum(given.values())
    net = out - credit
    rows = [{"name": k, "output": round(taken[k], 2), "input": round(given[k], 2), "amount": round(taken[k] - given[k], 2)}
            for k in sorted({*given, *taken})]
    return {"cards": [["GST on sales", out], ["Input credit", credit], ["Net payable" if net >= 0 else "Credit left", abs(net)]],
            "findings": ["No GST is booked in this period."] if not rows else [
                f"GST to pay after input credit is {rupees(net)}." if net > 0 else f"Nothing to pay: input credit is {rupees(-net)} more than the GST on sales."],
            **_table(ask, [["name", "Type", "text"], ["output", "On sales", "amount"], ["input", "Input credit", "amount"], ["amount", "Net", "amount"]], rows)}


def _one_account(ask):
    """(account type, id, name, page codes) of the single account the question names."""
    def only(found, name_of):
        if len(found) > 1:
            shown = ", ".join(name_of(x) for x in found[:5])
            raise CannotAnswer(f"Which one do you mean: {shown}{' …' if len(found) > 5 else ''}? Please write the full name.")
        return found[0]

    if ask.parties:
        p = only(ask.parties, lambda x: x.ledger_name)
        return "Vendor", p.id, p.ledger_name, ("accounting_ledger", "accounting_customer_ledger" if p.is_debtor else "accounting_vendor_ledger", "ledger_view")
    text = ask.plan["account"]
    if not text:
        raise CannotAnswer("Please name the party, bank or account whose ledger you want.")

    def search(model, code, *columns):
        exact = model.query.filter(or_(*[func.lower(c) == text.lower() for c in (code, *columns)])).all()
        if exact:
            return exact
        whole = func.concat_ws(" ", code, *columns)
        from app.modules.traceability.workbench_service import _like
        return model.query.filter(*[whole.ilike(_like(w), escape="\\") for w in text.split()]).limit(20).all()

    banks = search(BankCash, BankCash.bank_code, BankCash.bank_name, BankCash.bank_holder_name)
    if banks:
        b = only(banks, lambda x: f"{x.bank_name or x.bank_holder_name} ({x.bank_code})")
        return "BankCash", b.id, b.bank_name or b.bank_holder_name, ("accounting_ledger", "accounting_bank_ledger")
    heads = search(CCCode, CCCode.cc_code, CCCode.cc_name)
    if heads:
        c = only(heads, lambda x: f"{x.cc_name} ({x.cc_code})")
        return "CC", c.id, c.cc_name, ("accounting_ledger", "accounting_cc_ledger")
    raise CannotAnswer(f"I did not find a bank or account named “{text}”.")


def _ledger(ask):
    kind, account_id, name, pages = _one_account(ask)
    mine = ask.access.projects_for_pages(pages)
    codes = mine if ask.codes is None else ask.codes if mine is None else [c for c in ask.codes if c in mine]
    if codes == []:
        raise CannotAnswer(f"You do not have permission to see the ledger of {name}.")
    if not ask.parties:
        ask.filters.append(["Account", name])
    first, last = ask.period()
    d = _data(ledgers.get_general_ledger({"account_type": kind, "account_id": account_id, "from_date": _iso(first),
                                          "to_date": _iso(last), "project_codes": codes}))
    side = lambda v: f"{rupees(abs(v))} {'Dr' if v >= 0 else 'Cr'}"  # noqa: E731
    closing = d["closingBalance"]
    findings = [f"Closing balance is {side(closing)}."]
    if kind == "Vendor" and abs(closing) >= 1:
        findings[0] += " They owe us this amount." if closing > 0 else " We owe them this amount."
    rows = [{"date": e["date"], "no": e["voucherNo"], "href": ledgers._doc_link(e["sourceType"], e["sourceId"]), "debit": e["debit"] or None,
             "credit": e["credit"] or None, "balance": e["balance"], "type": e["sourceTypeLabel"], "particulars": e["particulars"] or e["narration"]}
            for e in d["entries"]]
    limit = ask.plan["limit"] or LEDGER_ROWS
    ask.notes.append("A balance with a minus sign is a credit (Cr) balance.")
    if len(rows) > limit:
        ask.notes.append(f"Only the last {limit} entries are listed. The balances are for all of them.")
    return {"cards": [["Opening", d["openingBalance"]], ["Debit", d["totalDebit"]], ["Credit", d["totalCredit"]], ["Closing", closing]],
            "findings": findings, **_table(ask, [["date", "Date", "date"], ["no", "Voucher", "link"], ["debit", "Debit", "amount"],
                                                ["credit", "Credit", "amount"], ["balance", "Balance", "amount"], ["type", "Type", "text"],
                                                ["particulars", "Particulars", "text"]], rows[-limit:] if rows else [], limit),
            "totalRows": len(rows)}


def _cash_flow(ask):
    from app.modules.finance.cash_flow.service import get_cash_flow
    month = ask.plan["from"] or ask.plan["today"]
    if ask.codes is not None and len(ask.codes) > 1:
        raise CannotAnswer("Cash flow is shown for one project at a time. Please name the project.")
    code = ask.codes[0] if ask.codes else None
    d = _data(get_cash_flow({"month": f"{month:%Y-%m}", "projectCode": code}, {"id": ask.user_id, "role": ask.access.role}))
    ask.filters.append(["Month", f"{month:%B %Y}"])
    if ask.plan["to"] and f"{ask.plan['to']:%Y-%m}" != f"{month:%Y-%m}":
        ask.notes.append("Cash flow is shown for one month; this is the first month of the period.")
    t = d["totals"]
    rows = [{"name": w["label"], "dates": f"{date.fromisoformat(w['start']):%d %b} to {date.fromisoformat(w['end']):%d %b}", "inflow": w["inflow"],
             "outflow": w["outflow"], "amount": w["net"], "received": w["received"], "paid": w["paid"]} for w in d["weeks"]]
    short = [r["name"] for r in rows if r["amount"] < 0]
    return {"cards": [["Expected in", t["inflow"]], ["Expected out", t["outflow"]], ["Net", t["net"]]],
            "findings": [f"More money goes out than comes in during {', '.join(short)}." if short else "No week is short of money.",
                         f"So far {rupees(t['received'])} is received and {rupees(t['paid'])} is paid."],
            **_table(ask, [["name", "Week", "text"], ["dates", "Dates", "text"], ["inflow", "In", "amount"], ["outflow", "Out", "amount"],
                           ["amount", "Net", "amount"], ["received", "Received", "amount"], ["paid", "Paid", "amount"]], rows)}


RUNNERS = {
    "gst_reconcile_purchases": _gst_reconcile, "gst_reconcile_sales": _gst_reconcile,
    "unpaid_purchases": _unpaid, "unpaid_sales": _unpaid, "party_position": _party_position,
    "reconcile_vendors": _reconcile, "reconcile_customers": _reconcile, "bank_reconciliation": _bank_reconciliation,
    "duplicate_bills": _duplicates, "books_check": _books_check, "profit_loss": _profit_loss, "expenses": _expenses,
    "balance_sheet": _balance_sheet, "trial_balance": _trial_balance, "gst_summary": _gst, "ledger": _ledger,
    "cash_flow": _cash_flow,
}

"""
Invoice track: every approved tax invoice of a project with what settled it, document by document,
and what is still to be paid. The amounts come from figures() — the rule payments, receipts, notes
and journals are checked against — and the settling documents always add up to them:

    invoice total = paid + adjusted (advance, notes, journals) + waiting (not approved yet) + remaining

reconcile() sets the invoices of each party against its ledger account, document by document.
"""
import re
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import func
from sqlalchemy.orm import joinedload, selectinload

from app.extensions import db
from app.models.advanceAdjustment import AdvanceAdjustmentMaster
from app.models.bankStatement import BankTransaction, BankTransactionLink
from app.models.billPaymentReceipt import BillPaymentReceiptMaster
from app.models.journalEntry import JournalEntryLine, JournalEntryMaster
from app.models.saleBill import SaleBillMaster
from app.models.saleReceipt import SaleReceiptMaster
from app.models.saleReceiptBilling import SaleReceiptBillingMaster
from app.response import res
from app.utils.date_utils import fmt_date, parse_date, today_ist
from app.utils.pagination import paginate_list
from .balance import MODEL, NOTE, active_invoices, figures, invoice_no, party_of
from .journal_link import DEAD, ZERO, d2, journal_nets
from .service import kind_of, orders_of

ROUND = Decimal("1.00")                     # up to ₹1 left is round off: the invoice is settled
STATUS = ("unpaid", "part", "waiting", "paid")
ZERO_SUMS = ("total", "paid", "adjusted", "waiting", "remaining")


def user_date(kind, bill):
    """The date on the invoice itself: the vendor's bill date; for a sale our invoice date."""
    return (bill.vendor_bill_date or bill.processing_date) if kind == "purchase" else bill.invoice_date


# ── what settled the invoices ────────────────────────────────────

def _bank(doc):
    """Where the money went out of / came in to."""
    account = doc.bank_account if doc.payment_mode == "Bank" else doc.cash_account
    return {"mode": doc.payment_mode, "utr": doc.utr_voucher_no or None,
            "account": (account.bank_holder_name or account.bank_name) if account else None}


def _statement_days(column, ids):
    """{payment / receipt id: day of its line in the bank statement}"""
    if not ids:
        return {}
    L, T = BankTransactionLink, BankTransaction
    return dict(db.session.query(column, func.min(T.transaction_date)).select_from(L)
                .join(T, T.id == L.transaction_id).filter(column.in_(ids)).group_by(column).all())


def _entry(kind, doc_id, doc_no, day, amount, status, **more):
    return {"kind": kind, "docId": doc_id, "docNo": doc_no, "date": fmt_date(day), "_day": day or date.min,
            "amount": float(amount), "approved": status == "Approved", "status": status, **more}


def _with_bank(entry, doc, days, bank_id):
    """Money documents also say whether the bank statement has them (cash has no statement)."""
    entry.update(_bank(doc))
    if doc.payment_mode == "Bank":
        entry["bankDate"] = fmt_date(days.get(bank_id))
        entry["inBank"] = bank_id in days
    return entry


def _payments(bills, out):
    from app.modules.finance.bill_payment.open_amounts import payment_parts, proformas_behind
    ids = [b.id for b in bills]
    behind = proformas_behind(set(ids))                           # money paid on the proforma is on the tax bill
    tax_of = {p: t for t, ps in behind.items() for p in ps}
    amounts = defaultdict(Decimal)
    for bill_id, receipt_id, _, amount in payment_parts({*ids, *tax_of}):
        amounts[bill_id, receipt_id] += Decimal(str(amount))
    docs = {r.id: r for r in BillPaymentReceiptMaster.query.options(
        joinedload(BillPaymentReceiptMaster.bank_account), joinedload(BillPaymentReceiptMaster.cash_account))
        .filter(BillPaymentReceiptMaster.id.in_({r for _, r in amounts}))} if amounts else {}
    days = _statement_days(BankTransactionLink.payment_id, list(docs))
    numbers = dict(db.session.query(MODEL["purchase"].id, MODEL["purchase"].purchase_bill_no)
                   .filter(MODEL["purchase"].id.in_(list(tax_of)))) if tax_of else {}
    for (bill_id, receipt_id), amount in amounts.items():
        r = docs[receipt_id]
        if d2(amount):
            out[tax_of.get(bill_id, bill_id)].append(_with_bank(
                _entry("payment", r.id, r.receipt_no, r.payment_date, d2(amount), r.workflow_status,
                       onProforma=numbers.get(bill_id)), r, days, r.id))


def _advances(ids, out):
    A, P = AdvanceAdjustmentMaster, BillPaymentReceiptMaster
    rows = A.query.options(joinedload(A.payment_request)).filter(A.purchase_bill_id.in_(ids), A.workflow_status == "Approved").all()
    requests = {a.payment_request_id for a in rows if a.payment_request_id}
    paid = defaultdict(list)                                       # the payment the advance itself was made with
    for p in (P.query.options(joinedload(P.bank_account), joinedload(P.cash_account))
              .filter(P.payment_request_id.in_(requests), P.payment_type == "advance", P.workflow_status == "Approved")
              .order_by(P.id)) if requests else ():
        paid[p.payment_request_id].append(p)
    for a in rows:
        made = paid.get(a.payment_request_id, [])
        e = _entry("advance", a.id, a.adjustment_no, a.adjustment_date, d2(a.amount), a.workflow_status,
                   requestNo=a.payment_request.pr_no if a.payment_request else None,
                   advance=[{"docId": p.id, "docNo": p.receipt_no, "date": fmt_date(p.payment_date)} for p in made])
        if made:
            e.update(_bank(made[0]))
        out[a.purchase_bill_id].append(e)


def _receipts(project, bills, figs, out):
    """Receipt billings name the invoice by its number. Money that came on a proforma is handed to its
    tax invoices, as far as open_invoices() counts it there."""
    from app.modules.finance.sale_receipt_billing.open_amounts import certified_of, is_proforma
    S = SaleReceiptBillingMaster
    proformas = [p for p in SaleBillMaster.query.filter_by(project_code=project, workflow_status="Approved").order_by(SaleBillMaster.id)
                 if is_proforma(p)]
    numbers = {b.sale_bill_no for b in [*bills, *proformas]}
    by_no = defaultdict(list)
    for s in S.query.filter(S.project_code == project, S.workflow_status.notin_(DEAD), S.invoice_no.in_(numbers)).order_by(S.id):
        by_no[s.invoice_no].append(s)
    money = {r.id: r for r in SaleReceiptMaster.query.options(
        joinedload(SaleReceiptMaster.bank_account), joinedload(SaleReceiptMaster.cash_account))
        .filter(SaleReceiptMaster.id.in_({s.receipt_id for ss in by_no.values() for s in ss if s.receipt_id}))}
    days = _statement_days(BankTransactionLink.receipt_id, list(money))

    def add(bill, s, amount, proforma=None):
        e = _entry("receipt", s.id, s.srb_no, s.srb_date or (money[s.receipt_id].entry_date if s.receipt_id in money else None),
                   amount, s.workflow_status, onProforma=proforma)
        r = money.get(s.receipt_id)
        if r:
            e.update(receiptId=r.id, receiptNo=r.receipt_no, receiptDate=fmt_date(r.entry_date))
            _with_bank(e, r, days, r.id)
        out[bill.id].append(e)

    extra = {}
    for b in bills:
        own = ZERO
        for s in by_no.get(b.sale_bill_no, ()):
            amount = d2(s.basic_amount) + d2(s.gst_amount)
            if amount:
                add(b, s, amount)
                own += amount
        extra[b.id] = d2(figs[b.id]["paidAmount"]) + d2(figs[b.id]["inProgressAmount"]) - own
    if any(v > 0 for v in extra.values()):
        certs = certified_of([*bills, *proformas])
        for p in proformas:
            pool = [[s, d2(s.basic_amount) + d2(s.gst_amount)] for s in by_no.get(p.sale_bill_no, ())]
            for b in sorted(bills, key=lambda x: x.id):
                if not certs[b.id] & certs[p.id]:
                    continue
                for slot in pool:
                    part = min(slot[1], extra[b.id])
                    if part > 0:
                        add(b, slot[0], part, p.sale_bill_no)
                        slot[1] -= part
                        extra[b.id] -= part


def _cuts(kind, ids, out):
    """Debit / credit notes and journals."""
    N, fk = NOTE[kind]
    for n in N.query.options(selectinload(N.items)).filter(fk.in_(ids), N.workflow_status.notin_(DEAD)):
        out[getattr(n, fk.key)].append(_entry(
            "note", n.id, n.debit_note_no if kind == "purchase" else n.credit_note_no, n.entry_date, d2(n.total_amount),
            n.workflow_status, reason=", ".join(dict.fromkeys(i.reason for i in n.items if i.reason)) or None))
    nets = [(b, j, s, net) for b, j, s, net in journal_nets(kind, ids) if net and (s == "Approved" or net > 0)]
    docs = {j.id: j for j in JournalEntryMaster.query.options(
        selectinload(JournalEntryMaster.lines).joinedload(JournalEntryLine.cc))
        .filter(JournalEntryMaster.id.in_({j for _, j, _, _ in nets}))} if nets else {}
    for bill_id, journal_id, status, net in nets:
        j = docs[journal_id]
        names = dict.fromkeys(ln.cc.cc_name or ln.cc.cc_code for ln in j.lines if ln.cc)
        out[bill_id].append(_entry("journal", j.id, j.voucher_no, j.entry_date, net, status, reason=", ".join(names) or None))


def settlements(kind, project, bills, figs):
    """{invoice id: [documents that settled it, oldest first]} in a fixed number of queries."""
    out = defaultdict(list)
    ids = [b.id for b in bills]
    if not ids:
        return out
    if kind == "purchase":
        _payments(bills, out)
        _advances(ids, out)
    else:
        _receipts(project, bills, figs, out)
    _cuts(kind, ids, out)
    for entries in out.values():
        entries.sort(key=lambda e: (e["_day"], e["kind"], e["docId"]))
    return out


# ── the report ───────────────────────────────────────────────────

def _status(settled, waiting, left):
    if left > ROUND:
        return "part" if settled or waiting else "unpaid"
    return "waiting" if waiting else "paid"


def _row(kind, bill, f, entries, today):
    purchase = kind == "purchase"
    party, day = party_of(kind, bill), user_date(kind, bill)
    waiting = d2(f["lockedAmount"])
    adjusted = d2(f["advanceAmount"]) + d2(f["noteAmount"]) + d2(f["journalAmount"]) + d2(f["inProgressAmount"]) - waiting
    left = max(f["_open"], ZERO)
    status = _status(d2(f["paidAmount"]) + adjusted, waiting, left)
    return {
        "id": bill.id,
        # the numbers people know: the vendor's own bill, the client's order
        "invoiceNo": (bill.vendor_bill_no or bill.purchase_bill_no) if purchase else bill.sale_bill_no,
        "invoiceDate": fmt_date(day),
        "orders": [{"orderNo": o["orderNo"], "orderDate": o["orderDate"]} for o in orders_of(kind, bill)],
        "partyId": f["partyId"], "partyName": f["partyName"], "partyCode": party.ledger_code if party else None,
        # then ours
        "erpNo": bill.purchase_bill_no if purchase else None,
        "erpDate": fmt_date(bill.processing_date) if purchase else None,
        "erpOrderNo": None if purchase else ", ".join(dict.fromkeys(o["erpNo"] for o in orders_of(kind, bill) if o["erpNo"])) or None,
        "sourceNo": bill.brr_no if purchase else
        ", ".join(dict.fromkeys(s.certified_bill_no for s in bill.sources if s.certified_bill_no)) or bill.certified_bill_no,
        "total": f["totalAmount"], "paid": f["paidAmount"], "adjusted": float(adjusted), "waiting": float(waiting),
        "remaining": float(left), "status": status,
        "days": (today - day).days if day and status in ("unpaid", "part") else None,
        "notInBank": sum(1 for e in entries if e["approved"] and e.get("inBank") is False),
        "entries": entries, "_day": day, "_gstin": f["partyGstin"],
    }


_PLAIN = re.compile(r"[^a-z0-9]")


def _text(row):
    """All a person may look for: our numbers and theirs, party, bank, UTR, amounts."""
    parts = [row["invoiceNo"], row["erpNo"], row["erpOrderNo"], row["sourceNo"], row["partyName"], row["partyCode"], row["_gstin"],
             f"{row['total']:.2f}", f"{row['remaining']:.2f}", *(o["orderNo"] for o in row["orders"])]
    for e in row["entries"]:
        parts += [e["docNo"], e.get("receiptNo"), e.get("utr"), e.get("account"), e.get("requestNo"), e.get("reason"),
                  f"{e['amount']:.2f}", *(a["docNo"] for a in e.get("advance", ()))]
    return " ".join(str(p) for p in parts if p).lower()


def _finds(words, row):
    """Every word, in any order. 'ra02' also finds 'RA/02', '1,18,000' finds 118000.00."""
    text = _text(row)
    plain = None
    for w in words:
        if w in text:
            continue
        short = _PLAIN.sub("", w)
        if len(short) < 3:
            return False
        plain = plain if plain is not None else " ".join(_PLAIN.sub("", t) for t in text.split())
        if short not in plain:
            return False
    return True


def _period(day, by):
    """(first day, last day) of the month or the week (Monday to Sunday) a day is in."""
    if by == "week":
        first = day - timedelta(days=day.weekday())
        return first, first + timedelta(days=6)
    first = day.replace(day=1)
    return first, (first + timedelta(days=32)).replace(day=1) - timedelta(days=1)


def _sum(rows):
    return {"count": len(rows), **{k: float(sum((d2(r[k]) for r in rows), ZERO)) for k in ZERO_SUMS}}


def _periods(rows, by):
    groups = defaultdict(list)
    for r in rows:
        if r["_day"]:
            groups[_period(r["_day"], by)].append(r)
    return [{"from": fmt_date(a), "to": fmt_date(b), **_sum(group)} for (a, b), group in sorted(groups.items(), reverse=True)]


def _load(kind, project, party_id=None, start=None, end=None):
    bills = [b for b in active_invoices(kind, project, party_id)
             if (not start or user_date(kind, b) >= start) and (not end or user_date(kind, b) <= end)]
    figs = figures(kind, bills)
    return bills, figs, settlements(kind, project, bills, figs)


def track(data):
    """
    ?type=sale|purchase&projectCode [&from&to&partyId&search&status&by=month|week&page&limit]
    status: unpaid | part | waiting | paid | bank (paid, but not in the bank statement).
    → {rows, summary, counts, periods, parties}; summary and periods cover every row that fits, not one page.
    """
    try:
        kind, project = kind_of(data.get("type")), (data.get("projectCode") or "").strip()
        if not project:
            return res("projectCode required", [], 400)
        start, end = parse_date(data.get("from") or None, "From"), parse_date(data.get("to") or None, "To")
        party = int(data["partyId"]) if str(data.get("partyId") or "").isdigit() else None
        bills, figs, entries = _load(kind, project, None, start, end)
        today = today_ist()
        rows = [_row(kind, b, figs[b.id], entries.get(b.id, []), today) for b in bills]
        parties = sorted({(r["partyId"], r["partyName"]) for r in rows if r["partyId"]}, key=lambda p: (p[1] or "").lower())
        if party:
            rows = [r for r in rows if r["partyId"] == party]
        words = (data.get("search") or "").lower().split()
        if words:
            rows = [r for r in rows if _finds(words, r)]
        counts = {"all": len(rows), **{s: sum(r["status"] == s for r in rows) for s in STATUS},
                  "bank": sum(r["notInBank"] > 0 for r in rows)}
        status = data.get("status")
        if status == "bank":
            rows = [r for r in rows if r["notInBank"]]
        elif status in STATUS:
            rows = [r for r in rows if r["status"] == status]
        rows.sort(key=lambda r: (r["_day"] or date.min, r["id"]), reverse=True)
        by = data.get("by") if data.get("by") in ("month", "week") else "month"
        out = {"summary": _sum(rows), "counts": counts, "by": by, "periods": _periods(rows, by),
               "parties": [{"id": i, "name": n} for i, n in parties]}
        page, _ = paginate_list(rows, 50)
        for r in page:
            r["period"] = fmt_date(_period(r["_day"], by)[0]) if r["_day"] else None
        out["rows"] = [_public(r) for r in page]
        return res("Invoice track fetched", out, 200)
    except ValueError as e:
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


def _public(row):
    return {**{k: v for k, v in row.items() if not k.startswith("_")},
            "entries": [{k: v for k, v in e.items() if not k.startswith("_") and v is not None} for e in row["entries"]]}


# ── reconcile with the accounts ──────────────────────────────────

SOURCE = {"payment": "bill_payment", "advance": "advance_adjustment", "receipt": "sale_receipt_billing", "journal": "journal_entry"}


def reconcile(data):
    """
    ?type&projectCode[&partyId] — for every party with an invoice:
        remaining on its invoices + not approved yet  =  what the accounts should show,
    against the balance of its ledger account, and the documents that make a difference: booked but
    not on an invoice (opening balance, a journal without invoice …), or on an invoice but not booked.
    """
    try:
        from app.models.accounting import AccountingLedger as A, AccountingLedgerLine as L
        kind, project = kind_of(data.get("type")), (data.get("projectCode") or "").strip()
        if not project:
            return res("projectCode required", [], 400)
        bills, figs, entries = _load(kind, project, data.get("partyId") or None)
        purchase = kind == "purchase"
        # what each approved document should have done to the party's balance
        due, names, parties = defaultdict(lambda: defaultdict(Decimal)), {}, {}
        for b in bills:
            f = figs[b.id]
            if not f["partyId"]:
                continue
            p = parties.setdefault(f["partyId"], {"partyId": f["partyId"], "partyName": f["partyName"],
                                                  "partyCode": party_of(kind, b).ledger_code, "invoices": 0,
                                                  "remaining": ZERO, "waiting": ZERO})
            p["invoices"] += 1
            p["remaining"] += f["_open"]
            p["waiting"] += d2(f["lockedAmount"])
            key = ("purchase_bill" if purchase else "sale_bill", b.id)
            due[f["partyId"]][key] += d2(f["totalAmount"])
            names[key] = (invoice_no(kind, b), b.processing_date if purchase else b.invoice_date)
            for e in entries.get(b.id, ()):
                if e["approved"]:
                    key = (SOURCE.get(e["kind"]) or ("debit_note" if purchase else "credit_note"), e["docId"])
                    due[f["partyId"]][key] -= d2(e["amount"])
                    names[key] = (e["docNo"], e["_day"])
        booked = defaultdict(lambda: defaultdict(Decimal))
        if parties:
            amount = db.case((L.dr_cr == ("Cr" if purchase else "Dr"), L.amount), else_=-L.amount)
            for vendor, source, source_id, no, day, net in (
                    db.session.query(L.vendor_id, A.source_type, A.source_id, func.min(A.voucher_no), func.min(A.posting_date), func.sum(amount))
                    .join(A, A.id == L.posting_id)
                    .filter(L.vendor_id.in_(list(parties)), A.project_code == project, A.is_reversal.is_(False), A.is_reversed.is_(False))
                    .group_by(L.vendor_id, A.source_type, A.source_id)):
                booked[vendor][source, source_id] += d2(net)
                names.setdefault((source, source_id), (no, day))
        rows = []
        for i, p in parties.items():
            differences = []
            for key in {*due[i], *booked[i]}:
                gap = booked[i].get(key, ZERO) - due[i].get(key, ZERO)
                if gap:
                    no, day = names[key]
                    differences.append({"source": key[0], "docId": key[1], "docNo": no, "date": fmt_date(day), "amount": float(gap),
                                        "booked": key in booked[i], "onInvoice": key in due[i]})
            differences.sort(key=lambda d: (d["date"] or "", d["docId"]))
            expected, ledger = p["remaining"] + p["waiting"], sum(booked[i].values(), ZERO)
            rows.append({**p, "remaining": float(p["remaining"]), "waiting": float(p["waiting"]), "expected": float(expected),
                         "ledger": float(ledger), "difference": float(ledger - expected), "differences": differences})
        rows.sort(key=lambda r: (not r["difference"], (r["partyName"] or "").lower()))
        keys = ("remaining", "waiting", "expected", "ledger", "difference")
        return res("Reconciled", {"rows": rows, "total": {k: float(sum((d2(r[k]) for r in rows), ZERO)) for k in keys}}, 200)
    except ValueError as e:
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)

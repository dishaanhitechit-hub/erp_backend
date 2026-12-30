"""
Cash Flow — weekly view of money coming in and going out.

Each month is split into weeks W1..W5 (default 1–7, 8–14, 15–21, 22–28,
29–month end). Users can change the ranges; they are saved per month for the
company ("ALL") or for one project. A project with no saved ranges uses the
company's, then the default.

Per week:
  * Sale bills (inflow)       — full bill amount, in the week of its due date:
                                invoice date + Payment Terms days ("30 Days").
                                No / unreadable terms → due on the invoice date.
  * Purchase bills (outflow)  — full bill amount, in the week of its
                                processing (billed) date.
  * Net                       — inflow − outflow.

Next to every booked amount the actual money so far (as of today, whatever the
date it came in):
  * Received — Approved sale receipts (Receipt › Billing) whose invoice no is
               the sale bill no, same project.
  * Paid     — Approved bill payments against the purchase bill (matched on its
               bill rows / GST, so one payment over many bills splits right)
               + active advance adjustments on the bill.

Bills counted: status Active and workflow Approved or waiting for approval
(Pending_Lx) — `statuses=approved` for Approved only, `statuses=all` to add
Drafts. Rejected / Reback / Cancelled are never counted.

Manual Input tab: people can type over the four figures of a week. Only typed
figures are stored (cash_flow_inputs); they never change the system figures.
The company view has its own typed figures, not the sum of the projects'.

Scope: projectCode given → that project's bills only. No projectCode → whole
company (admin only).
"""
import calendar
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.extensions import db
from app.models.billPaymentReceipt import BillPaymentReceiptGst, BillPaymentReceiptItem, BillPaymentReceiptMaster
from app.models.cashFlow import CashFlowInput, CashFlowWeek
from app.models.project import Project
from app.models.purchaseBill import PurchaseBillItem, PurchaseBillMaster
from app.models.saleBill import SaleBillMaster
from app.models.saleReceiptBilling import SaleReceiptBillingMaster
from app.response import res

COMPANY = "ALL"
PAGE = "cash_flow"
ADMIN_ROLES = {"admin", "super_admin"}
MAX_WEEKS = 5
INPUT_FIELDS = ("inflow", "received", "outflow", "paid")
MAX_INPUT = Decimal("99999999999999.99")
_SPILL = timedelta(days=7)          # a week may start / end up to 7 days outside its month
_TERMS_LOOKBACK = timedelta(days=400)
_EXCLUDED = ("Rejected", "Reback", "Cancelled")


# ── helpers ──────────────────────────────────────────────────────

def _d(v):
    return Decimal(str(v or 0))


def _f(v):
    return float(round(_d(v), 2))


def _fmt(d):
    return d.strftime("%Y-%m-%d") if d else None


def _parse_date(v):
    if isinstance(v, date):
        return v
    s = str(v or "").strip()[:10]
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _parse_month(v):
    """'2026-12' → (2026, 12); None if invalid."""
    m = re.fullmatch(r"(\d{4})-(\d{1,2})", str(v or "").strip())
    if not m:
        return None
    y, mo = int(m.group(1)), int(m.group(2))
    if not (1 <= mo <= 12 and 1900 <= y <= 9999):
        return None
    return y, mo


def _month_key(y, m):
    return f"{y:04d}-{m:02d}"


def terms_days(text):
    """'30 Days' → 30, '45' → 45, 'Immediate' / '' → 0."""
    m = re.search(r"\d+", str(text or ""))
    return int(m.group()) if m else 0


def default_weeks(y, m):
    last = calendar.monthrange(y, m)[1]
    spans = [(1, 7), (8, 14), (15, 21), (22, 28), (29, last)]
    return [
        {"weekNo": i, "start": date(y, m, a), "end": date(y, m, min(b, last))}
        for i, (a, b) in enumerate(spans, start=1) if a <= last
    ]


def _saved_weeks(scope, key):
    rows = (CashFlowWeek.query.filter_by(scope=scope, month=key)
            .order_by(CashFlowWeek.week_no).all())
    return [{"weekNo": r.week_no, "start": r.start_date, "end": r.end_date} for r in rows]


def _inputs(scope, key):
    """{week no: {field: typed amount}} of one month."""
    out = {}
    for r in CashFlowInput.query.filter_by(scope=scope, month=key):
        out.setdefault(str(r.week_no), {})[r.field] = _f(r.amount)
    return out


def weeks_for(project_code, y, m):
    """(weeks, source) — source is 'project', 'company' or 'default'."""
    key = _month_key(y, m)
    if project_code:
        w = _saved_weeks(project_code, key)
        if w:
            return w, "project"
    w = _saved_weeks(COMPANY, key)
    if w:
        return w, "company"
    return default_weeks(y, m), "default"


def _status_filter(model, statuses):
    q = [func.coalesce(model.status, "Active") == "Active",
         model.workflow_status.notin_(_EXCLUDED)]
    if statuses == "approved":
        q.append(model.workflow_status == "Approved")
    elif statuses != "all":
        q.append(model.workflow_status != "Draft")
    return q


# ── access ───────────────────────────────────────────────────────

def _access(project_code, user):
    """(can_view, can_edit) for this scope."""
    role = (user or {}).get("role")
    if role in ADMIN_ROLES:
        return True, True
    if not project_code:
        return False, False
    from app.modules.setting.permission_service import get_user_permissions
    project = Project.query.filter_by(project_code=project_code).first()
    if not project:
        return False, False
    perms = get_user_permissions(project.id, user.get("id")) or {}
    can_edit = bool(perms.get(f"{PAGE}.EDIT"))
    can_view = can_edit or bool(perms.get(f"{PAGE}.VIEW"))
    return can_view, can_edit


# ── data ─────────────────────────────────────────────────────────

def _sale_bills(lo, hi, project_code, statuses):
    q = SaleBillMaster.query.filter(
        SaleBillMaster.invoice_date >= lo - _TERMS_LOOKBACK,
        SaleBillMaster.invoice_date <= hi,
        *_status_filter(SaleBillMaster, statuses))
    if project_code:
        q = q.filter(SaleBillMaster.project_code == project_code)
    out = []
    for b in q.all():
        days = terms_days(b.payment_terms)
        due = b.invoice_date + timedelta(days=days)
        if not (lo <= due <= hi):
            continue
        out.append({
            "id": b.id,
            "uuid": b.sale_bill_uuid,
            "billNo": b.sale_bill_no,
            "invoiceDate": _fmt(b.invoice_date),
            "paymentTerms": b.payment_terms or "",
            "termsDays": days,
            "dueDate": _fmt(due),
            "_date": due,
            "projectCode": b.project_code,
            "partyName": (b.og_so.debtor.ledger_name if (b.og_so and b.og_so.debtor) else
                          (b.project.client_name if b.project else None)),
            "workflowStatus": b.workflow_status,
            "amount": _f(b.total_invoice_amount),
        })
    return out


def _purchase_bills(lo, hi, project_code, statuses):
    q = PurchaseBillMaster.query.filter(
        PurchaseBillMaster.processing_date >= lo,
        PurchaseBillMaster.processing_date <= hi,
        *_status_filter(PurchaseBillMaster, statuses))
    if project_code:
        q = q.filter(PurchaseBillMaster.project_code == project_code)
    return [{
        "id": b.id,
        "uuid": b.purchase_bill_uuid,
        "billNo": b.purchase_bill_no,
        "billDate": _fmt(b.processing_date),
        "vendorBillNo": b.vendor_bill_no,
        "vendorBillDate": _fmt(b.vendor_bill_date),
        "_date": b.processing_date,
        "projectCode": b.project_code,
        "partyName": b.vendor.ledger_name if b.vendor else None,
        "workflowStatus": b.workflow_status,
        "amount": _f(b.total_invoice_amount),
    } for b in q.all()]


def _received_map(bills):
    """{(project_code, sale_bill_no): amount received by Approved sale receipts}."""
    nos = {b["billNo"] for b in bills if b["billNo"]}
    if not nos:
        return {}
    rows = (db.session.query(SaleReceiptBillingMaster.project_code, SaleReceiptBillingMaster.invoice_no,
                             func.coalesce(func.sum(SaleReceiptBillingMaster.total_invoice_amount), 0))
            .filter(SaleReceiptBillingMaster.invoice_no.in_(nos),
                    SaleReceiptBillingMaster.workflow_status == "Approved",
                    func.coalesce(SaleReceiptBillingMaster.status, "Active") == "Active")
            .group_by(SaleReceiptBillingMaster.project_code, SaleReceiptBillingMaster.invoice_no).all())
    return {(p, n): _d(v) for p, n, v in rows}


def _paid_map(bill_ids):
    """{purchase bill id: paid} = Approved bill payments on its rows + GST, + advance adjusted."""
    ids = [i for i in bill_ids if i]
    if not ids:
        return {}
    paid = {i: Decimal("0") for i in ids}
    ok = (BillPaymentReceiptMaster.workflow_status == "Approved",
          BillPaymentReceiptMaster.payment_type != "advance",
          func.coalesce(BillPaymentReceiptMaster.status, "Active") == "Active")

    # bill rows — works for one payment over many bills too
    for bid, amt in (db.session.query(PurchaseBillItem.purchase_bill_id,
                                      func.coalesce(func.sum(BillPaymentReceiptItem.current_amount), 0))
                     .join(BillPaymentReceiptItem, BillPaymentReceiptItem.pb_item_id == PurchaseBillItem.id)
                     .join(BillPaymentReceiptMaster, BillPaymentReceiptMaster.id == BillPaymentReceiptItem.receipt_id)
                     .filter(PurchaseBillItem.purchase_bill_id.in_(ids), *ok)
                     .group_by(PurchaseBillItem.purchase_bill_id).all()):
        paid[bid] += _d(amt)

    # GST — plain type on a single-bill payment, "<bill id>:IGST" on a multi-bill one
    prefixed = db.or_(*[BillPaymentReceiptGst.gst_type.like(f"{i}:%") for i in ids])
    for gst_type, rid_bill, amt in (db.session.query(BillPaymentReceiptGst.gst_type,
                                                     BillPaymentReceiptMaster.purchase_bill_id,
                                                     BillPaymentReceiptGst.current_amount)
                                    .join(BillPaymentReceiptMaster, BillPaymentReceiptMaster.id == BillPaymentReceiptGst.receipt_id)
                                    .filter(db.or_(db.and_(BillPaymentReceiptMaster.purchase_bill_id.in_(ids),
                                                           ~BillPaymentReceiptGst.gst_type.contains(":")),
                                                   prefixed), *ok).all()):
        if ":" in (gst_type or ""):
            head = gst_type.split(":", 1)[0]
            bid = int(head) if head.isdigit() else None
        else:
            bid = rid_bill
        if bid in paid:
            paid[bid] += _d(amt)

    from app.modules.finance.advance_adjustment.service import adjusted_by_bill
    for bid, amt in adjusted_by_bill(ids).items():
        if bid in paid:
            paid[bid] += _d(amt)
    return paid


def _settle(sales, purchases):
    """Add received / paid / balance to each bill row."""
    rec = _received_map(sales)
    for b in sales:
        got = rec.get((b["projectCode"], b["billNo"]), Decimal("0"))
        b["received"] = _f(got)
        b["balance"] = _f(_d(b["amount"]) - got)
    paid = _paid_map([b["id"] for b in purchases])
    for b in purchases:
        out = paid.get(b["id"], Decimal("0"))
        b["paid"] = _f(out)
        b["balance"] = _f(_d(b["amount"]) - out)


def _sum(rows, key):
    return sum((_d(r[key]) for r in rows), Decimal("0"))


def _strip(rows):
    return [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows]


# ══════════════════════════════════════════════════════════════════
# PUBLIC
# ══════════════════════════════════════════════════════════════════

def get_cash_flow(params, user):
    try:
        ym = _parse_month(params.get("month")) or (date.today().year, date.today().month)
        y, m = ym
        project_code = (params.get("projectCode") or "").strip() or None
        statuses = (params.get("statuses") or "submitted").strip().lower()
        if statuses not in ("approved", "submitted", "all"):
            statuses = "submitted"

        if project_code and not Project.query.filter_by(project_code=project_code).first():
            return res("Project not found", [], 404)
        can_view, can_edit = _access(project_code, user)
        if not can_view:
            return res("Company cash flow is for admins only" if not project_code
                       else f"You do not have Cash Flow access in project {project_code}", [], 403)

        weeks, source = weeks_for(project_code, y, m)
        lo = min(w["start"] for w in weeks)
        hi = max(w["end"] for w in weeks)
        month_lo, month_hi = date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
        span_lo, span_hi = min(lo, month_lo), max(hi, month_hi)

        sales = _sale_bills(span_lo, span_hi, project_code, statuses)
        purchases = _purchase_bills(span_lo, span_hi, project_code, statuses)
        _settle(sales, purchases)

        out_weeks, used_s, used_p = [], set(), set()
        for w in weeks:
            s_in = [s for s in sales if w["start"] <= s["_date"] <= w["end"]]
            p_in = [p for p in purchases if w["start"] <= p["_date"] <= w["end"]]
            used_s.update(s["id"] for s in s_in)
            used_p.update(p["id"] for p in p_in)
            inflow, outflow = _sum(s_in, "amount"), _sum(p_in, "amount")
            received, paid = _sum(s_in, "received"), _sum(p_in, "paid")
            out_weeks.append({
                "weekNo": w["weekNo"],
                "label": f"W{w['weekNo']}",
                "start": _fmt(w["start"]),
                "end": _fmt(w["end"]),
                "days": (w["end"] - w["start"]).days + 1,
                "inflow": _f(inflow),
                "outflow": _f(outflow),
                "net": _f(inflow - outflow),
                "received": _f(received),
                "paid": _f(paid),
                "actualNet": _f(received - paid),
                "saleBills": _strip(sorted(s_in, key=lambda r: (r["_date"], r["billNo"] or ""))),
                "purchaseBills": _strip(sorted(p_in, key=lambda r: (r["_date"], r["billNo"] or ""))),
            })

        # bills of this month that fall in a gap between the chosen weeks
        gap_s = [s for s in sales if s["id"] not in used_s and month_lo <= s["_date"] <= month_hi]
        gap_p = [p for p in purchases if p["id"] not in used_p and month_lo <= p["_date"] <= month_hi]

        total_in = sum((_d(w["inflow"]) for w in out_weeks), Decimal("0"))
        total_out = sum((_d(w["outflow"]) for w in out_weeks), Decimal("0"))
        total_rec = sum((_d(w["received"]) for w in out_weeks), Decimal("0"))
        total_paid = sum((_d(w["paid"]) for w in out_weeks), Decimal("0"))
        project = Project.query.filter_by(project_code=project_code).first() if project_code else None
        return res("Cash flow fetched", {
            "month": _month_key(y, m),
            "projectCode": project_code,
            "scopeLabel": (project.project_name or project_code) if project else "All projects",
            "statuses": statuses,
            "weeksSource": source,
            "canEditWeeks": can_edit,
            "weeks": out_weeks,
            "inputs": _inputs(project_code or COMPANY, _month_key(y, m)),
            "totals": {
                "inflow": _f(total_in),
                "outflow": _f(total_out),
                "net": _f(total_in - total_out),
                "received": _f(total_rec),
                "paid": _f(total_paid),
                "actualNet": _f(total_rec - total_paid),
                "saleBillCount": sum(len(w["saleBills"]) for w in out_weeks),
                "purchaseBillCount": sum(len(w["purchaseBills"]) for w in out_weeks),
            },
            "outsideWeeks": {
                "saleBills": _strip(gap_s),
                "purchaseBills": _strip(gap_p),
                "inflow": _f(sum((_d(s["amount"]) for s in gap_s), Decimal("0"))),
                "outflow": _f(sum((_d(p["amount"]) for p in gap_p), Decimal("0"))),
            },
        }, 200)
    except Exception as e:
        return res(str(e), [], 500)


def _validate_weeks(raw, y, m):
    if not isinstance(raw, list) or not raw:
        return None, "weeks must be a non-empty list"
    if len(raw) > MAX_WEEKS:
        return None, f"At most {MAX_WEEKS} weeks (W1 to W{MAX_WEEKS})"
    month_lo = date(y, m, 1)
    month_hi = date(y, m, calendar.monthrange(y, m)[1])
    weeks = []
    for i, w in enumerate(raw, start=1):
        s, e = _parse_date((w or {}).get("start")), _parse_date((w or {}).get("end"))
        if not s or not e:
            return None, f"W{i}: start and end dates are required (YYYY-MM-DD)"
        if s > e:
            return None, f"W{i}: start date is after the end date"
        if s < month_lo - _SPILL or e > month_hi + _SPILL:
            return None, f"W{i}: dates must stay within the month (up to 7 days either side)"
        weeks.append({"weekNo": i, "start": s, "end": e})
    for a, b in zip(weeks, weeks[1:]):
        if b["start"] <= a["end"]:
            return None, f"W{b['weekNo']} must start after W{a['weekNo']} ends ({_fmt(a['end'])})"
    return weeks, None


def save_weeks(data, user):
    try:
        ym = _parse_month(data.get("month"))
        if not ym:
            return res("month required (YYYY-MM)", [], 400)
        y, m = ym
        project_code = (data.get("projectCode") or "").strip() or None
        if project_code and not Project.query.filter_by(project_code=project_code).first():
            return res("Project not found", [], 404)
        _, can_edit = _access(project_code, user)
        if not can_edit:
            return res("Only admins can change the company week ranges" if not project_code
                       else f"You do not have Cash Flow edit permission in project {project_code}", [], 403)
        weeks, err = _validate_weeks(data.get("weeks"), y, m)
        if err:
            return res(err, [], 400)

        scope, key = project_code or COMPANY, _month_key(y, m)
        CashFlowWeek.query.filter_by(scope=scope, month=key).delete()
        for w in weeks:
            db.session.add(CashFlowWeek(scope=scope, month=key, week_no=w["weekNo"],
                                        start_date=w["start"], end_date=w["end"],
                                        updated_by=user.get("id")))
        db.session.commit()
        return res("Week ranges saved", {
            "month": key, "projectCode": project_code,
            "weeks": [{"weekNo": w["weekNo"], "start": _fmt(w["start"]), "end": _fmt(w["end"])} for w in weeks],
        }, 200)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def reset_weeks(data, user):
    """Drop the saved ranges for this scope + month (back to company / default)."""
    try:
        ym = _parse_month(data.get("month"))
        if not ym:
            return res("month required (YYYY-MM)", [], 400)
        project_code = (data.get("projectCode") or "").strip() or None
        _, can_edit = _access(project_code, user)
        if not can_edit:
            return res("You cannot change these week ranges", [], 403)
        n = CashFlowWeek.query.filter_by(scope=project_code or COMPANY, month=_month_key(*ym)).delete()
        db.session.commit()
        return res("Week ranges reset", {"removed": n}, 200)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def _input_changes(raw, project_code):
    """([(month, week no, field, Decimal or None)], error)"""
    if not isinstance(raw, list) or not raw:
        return None, "Nothing to save"
    out, weeks = {}, {}
    for c in raw:
        c = c if isinstance(c, dict) else {}
        ym, week_no, field, amount = _parse_month(c.get("month")), c.get("weekNo"), c.get("field"), c.get("amount")
        if not ym or type(week_no) is not int or field not in INPUT_FIELDS:
            return None, "Each figure needs month (YYYY-MM), weekNo and field"
        key = _month_key(*ym)
        if key not in weeks:
            weeks[key] = {w["weekNo"] for w in weeks_for(project_code, *ym)[0]}
        if week_no not in weeks[key]:
            return None, f"W{week_no} is not a week of {key}"
        if amount is not None:
            try:
                amount = Decimal(str(amount)).quantize(Decimal("0.01"))
            except InvalidOperation:
                return None, f"W{week_no}: amount is not a number"
            if not amount.is_finite() or not (0 <= amount <= MAX_INPUT):
                return None, f"W{week_no}: amount must be zero or more"
        out[(key, week_no, field)] = amount
    return [(*k, v) for k, v in out.items()], None


def save_inputs(data, user):
    """{projectCode?, changes: [{month, weekNo, field, amount}]} — amount null = back to the system figure."""
    try:
        project_code = (data.get("projectCode") or "").strip() or None
        _, can_edit = _access(project_code, user)
        if not can_edit:
            return res("Only admins can change the company cash flow" if not project_code
                       else f"You do not have Cash Flow edit permission in project {project_code}", [], 403)
        changes, err = _input_changes(data.get("changes"), project_code)
        if err:
            return res(err, [], 400)
        scope = project_code or COMPANY
        for month, week_no, field, amount in changes:
            key = {"scope": scope, "month": month, "week_no": week_no, "field": field}
            if amount is None:
                CashFlowInput.query.filter_by(**key).delete()
                continue
            new = {"amount": amount, "updated_by": user.get("id"), "updated_at": datetime.utcnow()}
            db.session.execute(pg_insert(CashFlowInput).values(**key, **new)
                               .on_conflict_do_update(constraint="uq_cash_flow_input", set_=new))
        db.session.commit()
        return res("Cash flow figures saved", {"saved": len(changes)}, 200)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)

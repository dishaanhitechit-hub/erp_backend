"""Asset reports and dashboards — P4, ASSET_MANAGEMENT_PLAN.md §11 "P4 design".

Read-only. Quantity comes from asset_positions (today) or is rebuilt from the
asset ledger for a past date: every move writes ledger rows from slot → slot
(None = outside the register), reversals included, so the net of all rows up to
a date is the position on that date. Value = qty × batch unit cost (no
depreciation before P5).

Scope: a project (its page VIEW) or company-wide (am_asset_reports_org VIEW in
any project, or admin).
"""
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import func

from app.extensions import db
from app.models.asset import Asset
from app.models.assetMgmt import (
    AssetBatch, AssetCustody, AssetCustodyLine, AssetDisposal, AssetLedger, AssetLoan, AssetMaintenance,
    AssetPosition, AssetUnit,
)
from app.response import res

from .common import AssetError, d, f, iso, parse_date

ORG_PAGE = "am_asset_reports_org"
LIVE_LOAN = ("IN_TRANSIT", "OPEN", "PARTIALLY_RETURNED")
LIVE_CUSTODY = ("OPEN", "PARTIALLY_RETURNED")
AGE_BUCKETS = ((7, "0–7 days"), (30, "8–30 days"), (90, "31–90 days"), (None, "90+ days"))
Z = Decimal(0)


# ── access ──────────────────────────────────────────────────────────────────

def org_allowed(user_id, admin):
    if admin:
        return True
    from app.models.project_role import ProjectUserRole
    from app.modules.setting.permission_service import get_user_permissions
    for (pid,) in db.session.query(ProjectUserRole.project_id).filter_by(user_id=user_id).distinct():
        if get_user_permissions(pid, user_id).get(f"{ORG_PAGE}.VIEW"):
            return True
    return False


def scope(args, user_id, admin):
    """projectCode, or None for company-wide (needs the org page)."""
    p = (args.get("projectCode") or "").strip()
    if args.get("scope") == "org" or not p:
        if not org_allowed(user_id, admin):
            raise AssetError("Company-wide asset reports need the 'Asset Reports (Company)' page", 403)
        return None
    return p


# ── slots: (asset_code, batch_id, owner, holder, bucket) → qty ──────────────

def slots_today(project=None):
    q = db.session.query(AssetPosition.asset_code, AssetPosition.batch_id, AssetPosition.owner_project_code,
                         AssetPosition.holder_project_code, AssetPosition.bucket, AssetPosition.qty) \
        .filter(AssetPosition.qty != 0)
    if project:
        q = q.filter(db.or_(AssetPosition.owner_project_code == project, AssetPosition.holder_project_code == project))
    return {(c, b, o, h, k): d(qv) for c, b, o, h, k, qv in q.all()}


def slots_as_of(as_of, project=None):
    """Net of every ledger row dated on or before `as_of` (reversals included)."""
    out = defaultdict(Decimal)
    L = AssetLedger
    for side in ("to", "from"):
        owner, holder, bucket = (getattr(L, f"{side}_owner"), getattr(L, f"{side}_holder"),
                                 getattr(L, f"{side}_bucket"))
        q = db.session.query(L.asset_code, L.batch_id, owner, holder, bucket, func.sum(L.qty)) \
            .filter(L.txn_date <= as_of, bucket.isnot(None))
        if project:
            q = q.filter(db.or_(owner == project, holder == project))
        for c, b, o, h, k, qv in q.group_by(L.asset_code, L.batch_id, owner, holder, bucket).all():
            out[(c, b, o, h, k)] += d(qv) if side == "to" else -d(qv)
    return {k: v for k, v in out.items() if v != 0}


def _slots(as_of, project=None):
    if as_of is None or as_of >= date.today():
        return slots_today(project)
    return slots_as_of(as_of, project)


def _costs(batch_ids):
    if not batch_ids:
        return {}
    return {b.id: d(b.unit_cost) for b in AssetBatch.query.filter(AssetBatch.id.in_(batch_ids)).all()}


def _assets(codes):
    if not codes:
        return {}
    return {a.asset_code: a for a in Asset.query.filter(Asset.asset_code.in_(codes)).all()}


def _blank():
    return {"owned": Z, "ownedValue": Z, "atSite": Z, "atSiteValue": Z, "lentOut": Z, "borrowed": Z,
            "buckets": defaultdict(Decimal)}


def holdings_rows(as_of=None, project=None):
    """One row per (project, Asset Code), seen from that project:
    owned (anywhere), at site (held here, borrowed included), per-bucket at site,
    lent out, borrowed — qty and value at cost."""
    slots = _slots(as_of, project)
    cost = _costs({k[1] for k in slots})
    acc = defaultdict(_blank)
    for (code, batch, owner, holder, bucket), q in slots.items():
        v = q * cost.get(batch, Z)
        for p in {owner, holder}:
            if project and p != project:
                continue
            r = acc[(p, code)]
            if owner == p:
                r["owned"] += q
                r["ownedValue"] += v
                if holder != p:
                    r["lentOut"] += q
            if holder == p:
                r["atSite"] += q
                r["atSiteValue"] += v
                r["buckets"][bucket] += q
                if owner != p:
                    r["borrowed"] += q
    names = _assets({c for _, c in acc})
    rows = []
    for (p, code), r in sorted(acc.items()):
        a = names.get(code)
        rows.append({
            "projectCode": p, "assetCode": code, "assetName": a.asset_name if a else None,
            "trackingMode": (a.tracking_mode if a else None) or "BATCH",
            "owned": f(r["owned"]), "ownedValue": f(r["ownedValue"].quantize(Decimal("0.01"))),
            "atSite": f(r["atSite"]), "atSiteValue": f(r["atSiteValue"].quantize(Decimal("0.01"))),
            "lentOut": f(r["lentOut"]), "borrowed": f(r["borrowed"]),
            "buckets": {k: f(v) for k, v in r["buckets"].items() if v},
        })
    return rows


def holdings(args, user_id, admin):
    p = scope(args, user_id, admin)
    as_of = parse_date(args.get("asOf"), "asOf")
    if as_of and as_of > date.today():
        raise AssetError("asOf cannot be in the future")
    return res("Holdings", {"asOf": iso(as_of or date.today()), "scope": p or "ORG",
                            "rows": holdings_rows(as_of, p)}, 200)


# ── outstanding & overdue (loans both sides, custody) with ageing ───────────

def _age(due, today):
    if not due or due >= today:
        return None, None
    days = (today - due).days
    for limit, label in AGE_BUCKETS:
        if limit is None or days <= limit:
            return days, label
    return days, AGE_BUCKETS[-1][1]


def _label(codes):
    """"001 Scaffold Pipe 3m, 002 Laptop" for a set of Asset Codes — or for loan
    lines, whose item lines show "CEM-01 Cement (item)"."""
    codes = list(codes)
    if codes and hasattr(codes[0], "loan_id"):
        lines = codes
        items = sorted({f"{x.item_code} {x.item.item_name if x.item else ''}".strip() + " (item)"
                        for x in lines if x.is_item})
        assets = _label(x.asset_code for x in lines if x.asset_code)
        return ", ".join(([assets] if assets else []) + items)
    codes = set(codes)
    names = _assets(codes)
    return ", ".join(f"{c} {names[c].asset_name if c in names else ''}".strip() for c in sorted(codes))


def outstanding_rows(project=None, today=None):
    from .custody import outstanding as custody_outstanding
    from .loan_queries import _totals
    today = today or date.today()
    rows = []
    q = AssetLoan.query.filter(AssetLoan.status.in_(LIVE_LOAN))
    if project:
        q = q.filter(db.or_(AssetLoan.lender_project_code == project, AssetLoan.borrower_project_code == project))
    cost = {}
    for loan in q.all():
        t = _totals(loan.lines)
        out_qty = d(t["outstanding"]) + d(t["inTransit"])
        if out_qty <= 0:
            continue
        cost.update(_costs({x.batch_id for x in loan.lines if x.batch_id} - set(cost)))
        # still away from the lender = issued − cancelled − lost in transit − returned − written off
        value = sum(((d(x.qty_issued) - d(x.qty_cancelled) - d(x.qty_transit_lost) - d(x.qty_returned)
                      - d(x.qty_lost)) * (d(x.rate) if x.is_item else cost.get(x.batch_id, Z))
                     for x in loan.lines), Z)
        days, bucket = _age(loan.expected_return_date, today)
        # mixed units (assets in Nos + items in BAG…) are shown per unit, never as one sum
        qty_text = " + ".join(f"{d(u['outstanding']) + d(u['inTransit']):g} {u['unit']}"
                              for u in t["byUnit"] if d(u["outstanding"]) + d(u["inTransit"]) > 0) or None
        for side, mine, other in (("LENT", loan.lender_project_code, loan.borrower_project_code),
                                  ("BORROWED", loan.borrower_project_code, loan.lender_project_code)):
            if project and mine != project:
                continue
            rows.append({
                "kind": f"LOAN_{side}", "id": loan.id, "docNo": loan.loan_no, "projectCode": mine,
                "counterparty": other, "assets": _label(loan.lines),
                "since": iso(loan.issue_date), "due": iso(loan.expected_return_date), "qty": f(out_qty), "qtyText": qty_text,
                "value": f(value.quantize(Decimal("0.01"))), "daysOverdue": days, "ageing": bucket,
                "status": loan.status,
            })
    cq = AssetCustody.query.filter(AssetCustody.status.in_(LIVE_CUSTODY))
    if project:
        cq = cq.filter(AssetCustody.project_code == project)
    for c in cq.all():
        out_lines = [(x, custody_outstanding(x)) for x in c.lines]
        out_qty = sum((q for _, q in out_lines), Z)
        if out_qty <= 0:
            continue
        cost.update(_costs({x.batch_id for x in c.lines} - set(cost)))
        days, bucket = _age(c.expected_return_date, today)
        rows.append({
            "kind": "CUSTODY", "id": c.id, "docNo": c.custody_no, "projectCode": c.project_code,
            "counterparty": c.custodian_name, "employeeId": c.employee_id,
            "assets": _label(x.asset_code for x in c.lines), "since": iso(c.issue_date),
            "due": iso(c.expected_return_date), "qty": f(out_qty),
            "value": f(sum((q * cost.get(x.batch_id, Z) for x, q in out_lines), Z).quantize(Decimal("0.01"))),
            "daysOverdue": days, "ageing": bucket, "status": c.status,
        })
    rows.sort(key=lambda r: (-(r["daysOverdue"] or -1), r["docNo"]))
    return rows


def outstanding(args, user_id, admin):
    p = scope(args, user_id, admin)
    rows = outstanding_rows(p)
    if args.get("overdue") in ("1", "true"):
        rows = [r for r in rows if r["daysOverdue"]]
    ageing = defaultdict(lambda: {"count": 0, "qty": Z})
    for r in rows:
        if r["ageing"]:
            ageing[r["ageing"]]["count"] += 1
            ageing[r["ageing"]]["qty"] += d(r["qty"])
    return res("Outstanding", {
        "rows": rows,
        "ageing": [{"bucket": label, "count": ageing[label]["count"], "qty": f(ageing[label]["qty"])}
                   for _, label in AGE_BUCKETS],
    }, 200)


# ── maintenance ─────────────────────────────────────────────────────────────

def _maint_query(project, d_from=None, d_to=None):
    q = AssetMaintenance.query.filter(AssetMaintenance.status != "CANCELLED")
    if project:
        q = q.filter(AssetMaintenance.project_code == project)
    if d_from:
        q = q.filter(AssetMaintenance.start_date >= d_from)
    if d_to:
        q = q.filter(AssetMaintenance.start_date <= d_to)
    return q


def service_due(project=None, within_days=0, today=None):
    """Closed records whose next service is due (within N days) and that are the
    latest record of their unit / batch — a newer record means it was serviced."""
    today = today or date.today()
    q = _maint_query(project).filter(AssetMaintenance.status == "CLOSED",
                                     AssetMaintenance.next_service_due.isnot(None),
                                     AssetMaintenance.next_service_due <= today + timedelta(days=within_days))
    out = []
    for m in q.all():
        newer = AssetMaintenance.query.filter(
            AssetMaintenance.id > m.id, AssetMaintenance.status != "CANCELLED",
            (AssetMaintenance.unit_id == m.unit_id) if m.unit_id else
            ((AssetMaintenance.batch_id == m.batch_id) & AssetMaintenance.unit_id.is_(None))).first()
        if not newer:
            out.append(m)
    return out


def maintenance(args, user_id, admin):
    from .maintenance import out as maint_out
    p = scope(args, user_id, admin)
    d_from, d_to = parse_date(args.get("from"), "from"), parse_date(args.get("to"), "to")
    rows = [maint_out(m) for m in _maint_query(p, d_from, d_to).order_by(AssetMaintenance.id.desc()).all()]
    by_code, by_vendor = defaultdict(lambda: [0, Z, Z]), defaultdict(lambda: [0, Z, Z])
    for r in rows:
        for key, agg in ((r["assetCode"], by_code), (r["vendorName"] if r["doneBy"] == "VENDOR" else "In-house", by_vendor)):
            agg[key][0] += 1
            agg[key][1] += d(r["downtimeHours"])
            agg[key][2] += d(r["cost"])
    names = _assets(set(by_code))
    summ = lambda agg, label: [  # noqa: E731
        {label: k, "name": names[k].asset_name if label == "assetCode" and k in names else None,
         "records": v[0], "downtimeHours": f(v[1]), "cost": f(v[2])}
        for k, v in sorted(agg.items(), key=lambda kv: -kv[1][2])]
    return res("Maintenance report", {
        "rows": rows, "byAsset": summ(by_code, "assetCode"), "byVendor": summ(by_vendor, "vendor"),
        "serviceDue": [maint_out(m) for m in service_due(p, within_days=int(args.get("dueWithin") or 7))],
    }, 200)


# ── disposals & write-offs ──────────────────────────────────────────────────

def disposals(args, user_id, admin):
    from .disposals import out as disp_out
    p = scope(args, user_id, admin)
    d_from, d_to = parse_date(args.get("from"), "from"), parse_date(args.get("to"), "to")
    q = AssetDisposal.query.filter(AssetDisposal.workflow_status == "Approved")
    if p:
        q = q.filter(AssetDisposal.project_code == p)
    if d_from:
        q = q.filter(AssetDisposal.disposal_date >= d_from)
    if d_to:
        q = q.filter(AssetDisposal.disposal_date <= d_to)
    rows = []
    for x in q.order_by(AssetDisposal.disposal_date.desc(), AssetDisposal.id.desc()).all():
        o = disp_out(x, full=True)
        o.pop("lines", None)
        rows.append(o)
    # loan write-offs whose loss is not booked yet (draft / pending disposal)
    pend = AssetDisposal.query.filter(AssetDisposal.source_incident_id.isnot(None),
                                      AssetDisposal.workflow_status.notin_(("Approved", "Cancelled", "Rejected")))
    if p:
        pend = pend.filter(AssetDisposal.project_code == p)
    by_type = defaultdict(Decimal)
    for r in rows:
        by_type[r["disposalType"]] += d(r["totalValue"])
    return res("Disposals report", {
        "rows": rows, "byType": {k: f(v) for k, v in by_type.items()},
        "awaitingAccounting": [disp_out(x, full=False) for x in pend.all()],
    }, 200)


# ── reconciliation (admin) ──────────────────────────────────────────────────

def reconciliation(args, user_id, admin):
    """Must come back empty. (1) per batch: received = in register + left (net ledger);
    (2) positions = net ledger per slot; (3) INDIVIDUAL: active units per slot = position qty."""
    if not org_allowed(user_id, admin):
        raise AssetError("Reconciliation needs the 'Asset Reports (Company)' page", 403)
    problems = []
    today = slots_today()
    ledger = slots_as_of(date.max)
    for k in set(today) | set(ledger):
        if today.get(k, Z) != ledger.get(k, Z):
            problems.append({"check": "POSITION_VS_LEDGER", "assetCode": k[0], "batchId": k[1],
                             "slot": f"{k[2]}/{k[3]} {k[4]}", "positions": f(today.get(k, Z)),
                             "ledger": f(ledger.get(k, Z))})
    L = AssetLedger
    entered = dict(db.session.query(L.batch_id, func.sum(L.qty)).filter(L.from_bucket.is_(None), L.to_bucket.isnot(None),
                                                                         L.is_reversal.is_(False)).group_by(L.batch_id).all())
    entered_rev = dict(db.session.query(L.batch_id, func.sum(L.qty)).filter(L.to_bucket.is_(None), L.from_bucket.isnot(None),
                                                                             L.is_reversal.is_(True)).group_by(L.batch_id).all())
    in_reg = defaultdict(Decimal)
    for (c, b, o, h, k), q in today.items():
        in_reg[b] += q
    left = dict(db.session.query(L.batch_id, func.sum(L.qty)).filter(L.to_bucket.is_(None), L.from_bucket.isnot(None),
                                                                      L.is_reversal.is_(False)).group_by(L.batch_id).all())
    left_rev = dict(db.session.query(L.batch_id, func.sum(L.qty)).filter(L.from_bucket.is_(None), L.to_bucket.isnot(None),
                                                                          L.is_reversal.is_(True)).group_by(L.batch_id).all())
    for b in AssetBatch.query.filter(AssetBatch.is_reversed.is_(False)).all():
        got = d(entered.get(b.id)) - d(entered_rev.get(b.id))
        gone = d(left.get(b.id)) - d(left_rev.get(b.id))
        if got != d(b.qty_received) or got - gone != in_reg.get(b.id, Z):
            problems.append({"check": "BATCH_BALANCE", "assetCode": b.asset_code, "batchId": b.id,
                             "batchNo": b.batch_no, "received": f(b.qty_received), "entered": f(got),
                             "left": f(gone), "inRegister": f(in_reg.get(b.id, Z))})
    units = db.session.query(AssetUnit.batch_id, AssetUnit.owner_project_code, AssetUnit.holder_project_code,
                             AssetUnit.bucket, func.count(AssetUnit.id)) \
        .filter(AssetUnit.is_active.is_(True)) \
        .group_by(AssetUnit.batch_id, AssetUnit.owner_project_code, AssetUnit.holder_project_code, AssetUnit.bucket).all()
    ind = {a.asset_code for a in Asset.query.filter(Asset.tracking_mode == "INDIVIDUAL").all()}
    pos_by = {(k[1], k[2], k[3], k[4]): q for k, q in today.items() if k[0] in ind}
    unit_by = {(b, o, h, k): Decimal(n) for b, o, h, k, n in units}
    for k in set(pos_by) | set(unit_by):
        if pos_by.get(k, Z) != unit_by.get(k, Z):
            problems.append({"check": "UNITS_VS_POSITION", "batchId": k[0], "slot": f"{k[1]}/{k[2]} {k[3]}",
                             "positions": f(pos_by.get(k, Z)), "activeUnits": f(unit_by.get(k, Z))})
    return res("Reconciliation", {"ok": not problems, "problems": problems}, 200)


# ── dashboards ──────────────────────────────────────────────────────────────

def _sum(rows, key):
    return sum((d(r.get(key)) for r in rows), Z)


def project_dashboard(args, user_id, admin):
    from .alerts import collect
    p = (args.get("projectCode") or "").strip()
    if not p:
        raise AssetError("projectCode required")
    rows = holdings_rows(None, p)
    bucket_tot = defaultdict(Decimal)
    cost_here = defaultdict(Decimal)
    slots = slots_today(p)
    cost = _costs({k[1] for k in slots})
    for (c, b, o, h, k), q in slots.items():
        if h == p:
            bucket_tot[k] += q
            cost_here[k] += q * cost.get(b, Z)
    kpis = {
        "owned": f(_sum(rows, "owned")), "ownedValue": f(_sum(rows, "ownedValue")),
        "atSite": f(_sum(rows, "atSite")), "atSiteValue": f(_sum(rows, "atSiteValue")),
        "lentOut": f(_sum(rows, "lentOut")), "borrowed": f(_sum(rows, "borrowed")),
        **{k.lower(): f(bucket_tot.get(k, Z)) for k in ("AVAILABLE", "IN_USE", "MAINTENANCE", "DAMAGED",
                                                       "IN_TRANSIT", "EARMARKED")},
        "bucketValue": {k: f(v.quantize(Decimal("0.01"))) for k, v in cost_here.items()},
    }
    from .custody import outstanding as custody_outstanding
    out = outstanding_rows(p)
    od = [r for r in out if r["daysOverdue"]]
    from .loans import pending_receipt_items
    untagged = db.session.query(func.count(AssetUnit.id)).filter(
        AssetUnit.unit_tag.is_(None), AssetUnit.is_active.is_(True), AssetUnit.holder_project_code == p).scalar()
    tiles = {
        "overdueLent": sum(1 for r in od if r["kind"] == "LOAN_LENT"),
        "overdueBorrowed": sum(1 for r in od if r["kind"] == "LOAN_BORROWED"),
        "overdueCustody": sum(1 for r in od if r["kind"] == "CUSTODY"),
        "openMaintenance": AssetMaintenance.query.filter_by(project_code=p, status="OPEN").count(),
        "serviceDue": len(service_due(p, within_days=3)),
        "receiptsToConfirm": len(pending_receipt_items(p)),
        "disposalsPending": AssetDisposal.query.filter(
            AssetDisposal.project_code == p, AssetDisposal.workflow_status.like("Pending%")).count(),
        "unitsToTag": int(untagged or 0),
    }
    # custodians holding the most (open custody here)
    cust = defaultdict(Decimal)
    for x, c in (db.session.query(AssetCustodyLine, AssetCustody)
                 .join(AssetCustody, AssetCustody.id == AssetCustodyLine.custody_id)
                 .filter(AssetCustody.project_code == p, AssetCustody.status.in_(LIVE_CUSTODY)).all()):
        cust[c.custodian_name] += custody_outstanding(x)
    counter = defaultdict(lambda: {"lent": Z, "borrowed": Z})
    for r in out:
        if r["kind"].startswith("LOAN"):
            counter[r["counterparty"]]["lent" if r["kind"] == "LOAN_LENT" else "borrowed"] += d(r["qty"])
    return res("Asset dashboard", {
        "projectCode": p, "kpis": kpis, "tiles": tiles,
        "byAsset": [{"assetCode": r["assetCode"], "assetName": r["assetName"], "buckets": r["buckets"],
                     "atSite": r["atSite"], "lentOut": r["lentOut"]} for r in rows],
        "custodians": [{"name": k, "qty": f(v)} for k, v in sorted(cust.items(), key=lambda kv: -kv[1]) if v > 0][:10],
        "counterparties": [{"projectCode": k, "lent": f(v["lent"]), "borrowed": f(v["borrowed"])}
                           for k, v in sorted(counter.items())],
        "alerts": collect(p),
    }, 200)


def _months(n=12):
    t = date.today().replace(day=1)
    out = []
    for _ in range(n):
        out.append(t.strftime("%Y-%m"))
        t = (t - timedelta(days=1)).replace(day=1)
    return list(reversed(out))


def org_dashboard(args, user_id, admin):
    if not org_allowed(user_id, admin):
        raise AssetError("Company-wide asset dashboard needs the 'Asset Reports (Company)' page", 403)
    rows = holdings_rows(None, None)
    matrix = defaultdict(lambda: {"owned": Z, "ownedValue": Z, "atSite": Z, "lentOut": Z, "borrowed": Z,
                                  "buckets": defaultdict(Decimal)})
    for r in rows:
        m = matrix[r["projectCode"]]
        for k in ("owned", "ownedValue", "atSite", "lentOut", "borrowed"):
            m[k] += d(r[k])
        for b, q in r["buckets"].items():
            m["buckets"][b] += d(q)
    pairs = defaultdict(lambda: {"qty": Z, "value": Z, "overdueQty": Z, "loans": 0})
    for r in outstanding_rows(None):
        if r["kind"] == "LOAN_LENT":
            x = pairs[(r["projectCode"], r["counterparty"])]
            x["qty"] += d(r["qty"])
            x["value"] += d(r["value"])
            x["loans"] += 1
            if r["daysOverdue"]:
                x["overdueQty"] += d(r["qty"])
    months = _months()
    start = date.fromisoformat(months[0] + "-01")
    disp = defaultdict(Decimal)
    for x in AssetDisposal.query.filter(AssetDisposal.workflow_status == "Approved",
                                        AssetDisposal.disposal_date >= start).all():
        disp[x.disposal_date.strftime("%Y-%m")] += d(x.total_value)
    maint = defaultdict(Decimal)
    for m in AssetMaintenance.query.filter(AssetMaintenance.status == "CLOSED",
                                           AssetMaintenance.end_date >= start).all():
        maint[m.end_date.strftime("%Y-%m")] += d(m.cost)
    return res("Asset org dashboard", {
        "totals": {k: f(_sum(rows, k)) for k in ("owned", "ownedValue", "lentOut")},
        "projects": [{"projectCode": p, "owned": f(m["owned"]), "ownedValue": f(m["ownedValue"]),
                      "atSite": f(m["atSite"]), "lentOut": f(m["lentOut"]), "borrowed": f(m["borrowed"]),
                      "buckets": {k: f(v) for k, v in m["buckets"].items() if v}}
                     for p, m in sorted(matrix.items())],
        "loanPairs": [{"lender": a, "borrower": b, "loans": v["loans"], "qty": f(v["qty"]), "value": f(v["value"]),
                       "overdueQty": f(v["overdueQty"])} for (a, b), v in sorted(pairs.items())],
        "months": [{"month": mo, "disposedValue": f(disp.get(mo, Z)), "maintenanceCost": f(maint.get(mo, Z))}
                   for mo in months],
    }, 200)

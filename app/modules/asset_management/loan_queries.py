"""Read-only loan views: list, detail, Loan Ledger, per-project statement, picker."""
from datetime import date
from decimal import Decimal

from app.extensions import db
from app.models.asset import Asset
from app.models.assetMgmt import AssetLedger, AssetLoan, AssetLoanIncident, AssetLoanReturn, AssetReceipt, AssetUnit
from app.response import res

from .common import AssetError, d, f, iso, parse_date, ts
from .loans import free_positions, in_flight, outstanding, pending_transit, receipt_out
from .positions import slot

# effect of a ledger row on the loan's outstanding (received − returned − written off)
OUTSTANDING_EFFECT = {"LOAN_RECEIPT": 1, "RETURN_RECEIPT": -1, "WRITE_OFF": -1}
TXN_LABEL = {
    "LOAN_ISSUE": "Issued (in transit)", "LOAN_RECEIPT": "Received by borrower",
    "LOAN_DISPUTE": "Reported short", "DISPUTE_BACK": "Short qty back with lender",
    "TRANSIT_LOST": "Lost in transit", "EARMARK": "Earmarked from borrower's GRN",
    "EARMARK_RELEASE": "Earmark released", "RETURN_ISSUE": "Return sent",
    "OWNERSHIP_SWAP": "Ownership swapped (equivalent return)",
    "OWNERSHIP_SWAP_DAMAGED": "Ownership swapped (damaged, equivalent return)",
    "RETURN_RECEIPT": "Return received by lender", "INCIDENT_DAMAGED": "Damaged at borrower",
    "WRITE_OFF": "Lost — written off", "INCIDENT_LOST": "Lost — to be replaced",
}


def _totals(lines):
    z = Decimal(0)
    t = {k: z for k in ("issued", "received", "disputed", "returned", "lost", "cancelled", "transitLost")}
    for x in lines:
        t["issued"] += d(x.qty_issued)
        t["received"] += d(x.qty_received)
        t["disputed"] += d(x.qty_disputed)
        t["returned"] += d(x.qty_returned)
        t["lost"] += d(x.qty_lost)
        t["cancelled"] += d(x.qty_cancelled)
        t["transitLost"] += d(x.qty_transit_lost)
    t["outstanding"] = t["received"] - t["returned"] - t["lost"]
    t["inTransit"] = t["issued"] - t["received"] - t["cancelled"] - t["transitLost"]
    return {k: f(v) for k, v in t.items()}


def _overdue(loan):
    return bool(loan.expected_return_date and loan.expected_return_date < date.today()
                and loan.status in ("IN_TRANSIT", "OPEN", "PARTIALLY_RETURNED"))


def _loan_out(loan, project=None):
    codes = sorted({x.asset_code for x in loan.lines})
    names = {a.asset_code: a.asset_name for a in Asset.query.filter(Asset.asset_code.in_(codes)).all()} if codes else {}
    return {
        "id": loan.id, "loanNo": loan.loan_no, "ginId": loan.gin_id,
        "ginNo": loan.gin.gin_no if loan.gin else None, "ginUuid": loan.gin.gin_uuid if loan.gin else None,
        "lenderProjectCode": loan.lender_project_code, "borrowerProjectCode": loan.borrower_project_code,
        "role": ("LENDER" if project == loan.lender_project_code else
                 "BORROWER" if project == loan.borrower_project_code else None),
        "issueDate": iso(loan.issue_date), "expectedReturnDate": iso(loan.expected_return_date),
        "status": loan.status, "overdue": _overdue(loan),
        "assets": ", ".join(f"{c} {names.get(c) or ''}".strip() for c in codes),
        "createdTs": loan.created_at.isoformat() + "Z" if loan.created_at else None,
        **_totals(loan.lines),
    }


def loans(args):
    q = AssetLoan.query
    p, role = args.get("projectCode"), (args.get("role") or "").lower()
    if p:
        if role == "lender":
            q = q.filter(AssetLoan.lender_project_code == p)
        elif role == "borrower":
            q = q.filter(AssetLoan.borrower_project_code == p)
        else:
            q = q.filter(db.or_(AssetLoan.lender_project_code == p, AssetLoan.borrower_project_code == p))
    if args.get("status"):
        q = q.filter(AssetLoan.status.in_(args["status"].split(",")))
    rows = [_loan_out(x, p) for x in q.order_by(AssetLoan.id.desc()).all()]
    if args.get("overdue") in ("1", "true"):
        rows = [r for r in rows if r["overdue"]]
    return res("Loans", rows, 200)


def loan_detail(loan_id):
    from .incidents import out as incident_out
    from .returns import out as return_out
    loan = AssetLoan.query.get(loan_id)
    if not loan:
        raise AssetError("Loan not found", 404)
    o = _loan_out(loan)
    lines = []
    for x in loan.lines:
        asset = x.batch.asset if x.batch else None
        lines.append({
            "id": x.id, "assetCode": x.asset_code, "assetName": asset.asset_name if asset else None,
            "trackingMode": asset.tracking_mode if asset else None,
            "batchId": x.batch_id, "batchNo": x.batch.batch_no if x.batch else None,
            "unitId": x.unit_id, "unitTag": x.unit.unit_tag if x.unit else None,
            "serialNo": x.unit.serial_no if x.unit else None,
            "issued": f(x.qty_issued), "received": f(x.qty_received), "disputed": f(x.qty_disputed),
            "cancelled": f(x.qty_cancelled), "transitLost": f(x.qty_transit_lost),
            "returned": f(x.qty_returned), "lost": f(x.qty_lost),
            "inTransit": f(pending_transit(x)), "outstanding": f(outstanding(x)),
            "returnInFlight": f(in_flight(x.id)),
            "earmarked": f(sum((d(e.qty) for e in x.earmarks if e.status == "ACTIVE"), Decimal(0))),
        })
    o["lines"] = lines
    o["receipts"] = [receipt_out(r) for r in AssetReceipt.query.filter_by(loan_id=loan.id).order_by(AssetReceipt.id)]
    o["returns"] = [return_out(r, full=False) for r in
                    AssetLoanReturn.query.filter_by(loan_id=loan.id).order_by(AssetLoanReturn.id)]
    o["incidents"] = [incident_out(i) for i in
                      AssetLoanIncident.query.filter_by(loan_id=loan.id).order_by(AssetLoanIncident.id)]
    return res("Loan", o, 200)


def _effect(row):
    e = OUTSTANDING_EFFECT.get(row.txn_type, 0)
    return -e if row.is_reversal else e


def loan_ledger(loan_id):
    loan = AssetLoan.query.get(loan_id)
    if not loan:
        raise AssetError("Loan not found", 404)
    rows = AssetLedger.query.filter_by(loan_id=loan.id).order_by(AssetLedger.id).all()
    running, out = Decimal(0), []
    for r in rows:
        running += _effect(r) * d(r.qty)
        out.append({
            "id": r.id, "date": iso(r.txn_date), "txnType": r.txn_type,
            "label": ("Reversal: " if r.is_reversal else "") + TXN_LABEL.get(r.txn_type, r.txn_type),
            "assetCode": r.asset_code, "batchNo": r.batch.batch_no if r.batch else None,
            "unitTag": r.unit.unit_tag if r.unit else None, "qty": f(r.qty),
            "from": f"{r.from_owner}/{r.from_holder} {r.from_bucket}" if r.from_bucket else None,
            "to": f"{r.to_owner}/{r.to_holder} {r.to_bucket}" if r.to_bucket else None,
            "refType": r.ref_type, "refId": r.ref_id, "refNo": r.ref_no, "remarks": r.remarks,
            "isReversal": bool(r.is_reversal), "isReversed": bool(r.is_reversed),
            "outstanding": f(running), "by": r.creator.username if r.creator else None,
            "createdAt": ts(r.created_at),
        })
    return res("Loan ledger", {"loanNo": loan.loan_no, "rows": out}, 200)


STATEMENT_COLS = {"LOAN_ISSUE": "issued", "LOAN_RECEIPT": "received", "RETURN_RECEIPT": "returned",
                  "WRITE_OFF": "lost", "TRANSIT_LOST": "transitLost"}


def statement(args):
    """Per project: for each counterparty × Asset Code, lent and borrowed —
    opening outstanding, movements in the period, closing outstanding."""
    p = args.get("projectCode")
    if not p:
        raise AssetError("projectCode required")
    frm = parse_date(args.get("from"), "from")
    to = parse_date(args.get("to"), "to")
    q = (db.session.query(AssetLedger, AssetLoan).join(AssetLoan, AssetLoan.id == AssetLedger.loan_id)
         .filter(db.or_(AssetLoan.lender_project_code == p, AssetLoan.borrower_project_code == p)))
    if args.get("assetCode"):
        q = q.filter(AssetLedger.asset_code == args["assetCode"])
    if to:
        q = q.filter(AssetLedger.txn_date <= to)
    groups = {}
    for row, loan in q.order_by(AssetLedger.id).all():
        lent = loan.lender_project_code == p
        cp = loan.borrower_project_code if lent else loan.lender_project_code
        if args.get("counterparty") and cp != args["counterparty"]:
            continue
        key = ("LENT" if lent else "BORROWED", cp, row.asset_code)
        g = groups.setdefault(key, {"opening": Decimal(0), "issued": Decimal(0), "received": Decimal(0),
                                    "returned": Decimal(0), "lost": Decimal(0), "transitLost": Decimal(0),
                                    "loans": set()})
        g["loans"].add(loan.loan_no)
        sign = -1 if row.is_reversal else 1
        q_ = d(row.qty) * sign
        if frm and row.txn_date < frm:
            g["opening"] += _effect(row) * d(row.qty)
            continue
        col = STATEMENT_COLS.get(row.txn_type)
        if col:
            g[col] += q_
    names = {a.asset_code: a.asset_name for a in Asset.query.filter(
        Asset.asset_code.in_({k[2] for k in groups})).all()} if groups else {}
    out = []
    for (direction, cp, code), g in sorted(groups.items()):
        closing = g["opening"] + g["received"] - g["returned"] - g["lost"]
        out.append({
            "direction": direction, "counterparty": cp, "assetCode": code, "assetName": names.get(code),
            "loans": ", ".join(sorted(g["loans"])), "opening": f(g["opening"]), "issued": f(g["issued"]),
            "received": f(g["received"]), "returned": f(g["returned"]), "lost": f(g["lost"]),
            "transitLost": f(g["transitLost"]), "closing": f(closing),
        })
    return res("Loan statement", out, 200)


def available(args):
    """Picker for GIN / returns: own free batches (+ free tagged units) of a project."""
    p, code = args.get("projectCode"), args.get("assetCode")
    if not p or not code:
        raise AssetError("projectCode and assetCode required")
    asset = Asset.query.filter_by(asset_code=code).first()
    if not asset:
        raise AssetError("Asset Code not found", 404)
    oi = int(args["orderItemId"]) if args.get("orderItemId") else None
    out = []
    for pos, b in free_positions(code, slot(p), order_item_id=oi):
        units = AssetUnit.query.filter_by(batch_id=b.id, owner_project_code=p, holder_project_code=p,
                                          bucket="AVAILABLE", is_active=True).order_by(AssetUnit.id).all()
        out.append({
            "batchId": b.id, "batchNo": b.batch_no, "receiptDate": iso(b.receipt_date), "unitCost": f(b.unit_cost),
            "free": f(pos.qty), "sourceType": b.source_type,
            "units": [{"id": u.id, "unitTag": u.unit_tag, "serialNo": u.serial_no} for u in units if u.unit_tag],
            "untagged": sum(1 for u in units if not u.unit_tag),
        })
    return res("Available", {"assetCode": code, "assetName": asset.asset_name,
                             "trackingMode": asset.tracking_mode or "BATCH",
                             "totalFree": f(sum((d(r["free"]) for r in out), Decimal(0))), "batches": out}, 200)

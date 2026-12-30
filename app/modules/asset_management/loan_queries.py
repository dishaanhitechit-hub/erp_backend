"""Read-only loan views: list, detail, Loan Ledger, per-project statement, picker."""
from datetime import date, datetime
from decimal import Decimal

from app.extensions import db
from app.models.asset import Asset
from app.models.assetMgmt import AssetLedger, AssetLoan, AssetLoanIncident, AssetLoanReturn, AssetReceipt, AssetUnit
from app.response import res

from .common import AssetError, asset_names, d, f, iso, parse_date, ts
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


def _unit_of(x):
    """Assets count in Nos; items in their own unit (BAG, KG…) — never added together."""
    if not x.is_item:
        return "Nos"
    u = x.item.unit if x.item else None
    return (u.short_name or u.unit_name) if u else "Qty"


def _totals(lines):
    lines = list(lines)
    t = _sum(lines)
    groups = {}
    for x in lines:
        groups.setdefault(_unit_of(x), []).append(x)
    # one entry per unit; the UI shows "2 Nos + 30 BAG" instead of one mixed sum
    t["byUnit"] = [{"unit": u, **_sum(g)} for u, g in groups.items()] if len(groups) > 1 else []
    return t


def _sum(lines):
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


def _loan_out(loan, project=None, names=None):
    """names: {asset code: name} when a list has read them for all its rows."""
    codes = sorted({x.asset_code for x in loan.lines if x.asset_code})
    names = asset_names(codes) if names is None else names
    item_labels = sorted({f"{x.item_code} {x.item.item_name if x.item else ''}".strip()
                          for x in loan.lines if x.is_item})
    return {
        "id": loan.id, "loanNo": loan.loan_no, "ginId": loan.gin_id,
        "ginNo": loan.gin.gin_no if loan.gin else None, "ginUuid": loan.gin.gin_uuid if loan.gin else None,
        "lenderProjectCode": loan.lender_project_code, "borrowerProjectCode": loan.borrower_project_code,
        "role": ("LENDER" if project == loan.lender_project_code else
                 "BORROWER" if project == loan.borrower_project_code else None),
        "issueDate": iso(loan.issue_date), "expectedReturnDate": iso(loan.expected_return_date),
        "status": loan.status, "overdue": _overdue(loan),
        "assets": ", ".join([f"{c} {names.get(c) or ''}".strip() for c in codes] + item_labels),
        "hasItems": bool(item_labels),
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
    found = q.order_by(AssetLoan.id.desc()).all()
    names = asset_names(ln.asset_code for x in found for ln in x.lines)
    rows = [_loan_out(x, p, names) for x in found]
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
        if x.is_item:
            lines.append({
                "id": x.id, "isItem": True, "itemId": x.item_id, "itemCode": x.item_code,
                "itemName": x.item.item_name if x.item else None,
                "unit": x.item.unit.unit_name if x.item and x.item.unit else None,
                "stockLocation": x.stock_location, "rate": f(x.rate),
                "issued": f(x.qty_issued), "received": f(x.qty_received), "disputed": f(x.qty_disputed),
                "cancelled": f(x.qty_cancelled), "transitLost": f(x.qty_transit_lost),
                "returned": f(x.qty_returned), "lost": f(x.qty_lost),
                "inTransit": f(pending_transit(x)), "outstanding": f(outstanding(x)),
                "returnInFlight": f(in_flight(x.id)), "earmarked": 0,
                "outstandingValue": f((outstanding(x) * d(x.rate)).quantize(Decimal("0.01"))),
            })
            continue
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
    # item lines move stock_ledger, not the asset ledger: their events come from the loan's documents
    events = [(r.created_at, 0, r) for r in rows] + [(e.created_at, 1, e) for e in item_events(loan)]
    running, out = Decimal(0), []
    for _, _, r in sorted(events, key=lambda t: (t[0] or datetime.min, t[1])):
        running += _effect(r) * d(r.qty)
        if getattr(r, "item_code", None):
            out.append({
                "id": r.id, "date": iso(r.txn_date), "txnType": r.txn_type,
                "label": ("Reversal: " if r.is_reversal else "") + TXN_LABEL.get(r.txn_type, r.txn_type),
                "assetCode": None, "itemCode": r.item_code, "batchNo": None, "unitTag": None, "qty": f(r.qty),
                "from": r.from_, "to": r.to, "refType": r.ref_type, "refId": r.ref_id, "refNo": r.ref_no,
                "remarks": r.remarks, "isReversal": r.is_reversal, "isReversed": r.is_reversed,
                "outstanding": f(running), "by": r.by, "createdAt": ts(r.created_at),
            })
            continue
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


def item_events(loan):
    """Item-line movements of a loan, shaped like asset-ledger rows (for the Loan
    Ledger and the statement): issue, receipts, disputes, returns, reversals."""
    from types import SimpleNamespace as NS
    from app.models.assetMgmt import AssetLoanReturnLine, AssetReceiptLine
    lines = {x.id: x for x in loan.lines if x.is_item}
    if not lines:
        return []
    a, b = loan.lender_project_code, loan.borrower_project_code
    gin_no = f"GIN {loan.gin.gin_no}" if loan.gin else None

    def ev(n, txn, ll, qty, when, created, ref_type, ref_id, ref_no, frm, to_, remarks=None, by=None,
           reversal=False, reversed_=False):
        return NS(id=f"i{n}", txn_type=txn, item_code=ll.item_code, asset_code=None, qty=d(qty), txn_date=when,
                  created_at=created, ref_type=ref_type, ref_id=ref_id, ref_no=ref_no, from_=frm, to=to_,
                  remarks=remarks, by=by, is_reversal=reversal, is_reversed=reversed_)

    out, n = [], 0
    for ll in lines.values():
        n += 1
        out.append(ev(n, "LOAN_ISSUE", ll, ll.qty_issued, loan.issue_date, loan.created_at, "GIN", loan.gin_id,
                      gin_no, f"{a} stock", f"in transit to {b}", reversed_=loan.status == "CANCELLED"))
        if loan.status == "CANCELLED":
            n += 1
            out.append(ev(n, "LOAN_ISSUE", ll, ll.qty_issued, loan.issue_date, loan.updated_at, "GIN",
                          loan.gin_id, gin_no, f"in transit to {b}", f"{a} stock", reversal=True))
    rls = (AssetReceiptLine.query.filter(AssetReceiptLine.loan_line_id.in_(list(lines))).all())
    for rl in rls:
        rc, ll = rl.receipt, lines[rl.loan_line_id]
        by = rc.confirmer.username if rc.confirmer else None
        moves = []
        if rc.kind == "LOAN_IN":
            if d(rl.qty_received):
                moves.append(("LOAN_RECEIPT", rl.qty_received, "in transit", f"{b} stock"))
            if d(rl.qty_short):
                moves.append(("LOAN_DISPUTE", rl.qty_short, "in transit", "reported short"))
        elif rc.kind == "RETURN_IN":
            moves.append(("RETURN_RECEIPT", rl.qty_received, "in transit", f"{a} stock"))
        else:
            action = (rl.remark or "").split(":", 1)[0]
            moves.append({"RECEIVED": ("LOAN_RECEIPT", rl.qty_received, "disputed", f"{b} stock"),
                          "BACK_TO_STOCK": ("DISPUTE_BACK", rl.qty_received, "disputed", f"{a} stock"),
                          "LOST": ("TRANSIT_LOST", rl.qty_received, "disputed", "lost")}[action])
        for txn, q, frm, to_ in moves:
            n += 1
            out.append(ev(n, txn, ll, q, rc.receipt_date, rc.created_at, "ASSET_RECEIPT", rc.id, rc.receipt_no,
                          frm, to_, rl.remark, by, reversed_=bool(rc.is_reversed)))
            if rc.is_reversed:
                n += 1
                out.append(ev(n, txn, ll, q, rc.receipt_date, rc.created_at, "ASSET_RECEIPT", rc.id,
                              rc.receipt_no, to_, frm, rl.remark, by, reversal=True))
    for x in (AssetLoanReturnLine.query.filter(AssetLoanReturnLine.loan_line_id.in_(list(lines)),
                                               AssetLoanReturnLine.mode == "ITEM").all()):
        ret = x.ret
        if ret.workflow_status != "Approved":
            continue
        n += 1
        out.append(ev(n, "RETURN_ISSUE", lines[x.loan_line_id], x.qty, ret.return_date,
                      ret.final_approved_at or ret.updated_at, "LOAN_RETURN", ret.id, ret.return_no,
                      f"{b} stock{' / ' + x.stock_location if x.stock_location else ''}", f"in transit to {a}"))
    return out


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
    pairs = q.order_by(AssetLedger.id).all()
    if not args.get("assetCode"):
        loans_q = AssetLoan.query.filter(db.or_(AssetLoan.lender_project_code == p,
                                                AssetLoan.borrower_project_code == p))
        for loan in loans_q.all():
            for e in item_events(loan):
                if not to or e.txn_date <= to:
                    pairs.append((e, loan))
    groups = {}
    for row, loan in pairs:
        lent = loan.lender_project_code == p
        cp = loan.borrower_project_code if lent else loan.lender_project_code
        if args.get("counterparty") and cp != args["counterparty"]:
            continue
        key = ("LENT" if lent else "BORROWED", cp, row.asset_code or f"ITEM:{row.item_code}")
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
    from app.models.item import Item
    icodes = {k[2][5:] for k in groups if k[2].startswith("ITEM:")}
    names.update({f"ITEM:{i.item_code}": i.item_name for i in Item.query.filter(Item.item_code.in_(icodes)).all()}
                 if icodes else {})
    out = []
    for (direction, cp, code), g in sorted(groups.items()):
        closing = g["opening"] + g["received"] - g["returned"] - g["lost"]
        is_item = code.startswith("ITEM:")
        out.append({
            "direction": direction, "counterparty": cp, "assetCode": code[5:] if is_item else code,
            "assetName": names.get(code), "isItem": is_item,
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
            "free": f(pos.qty), "sourceType": b.source_type, "supplierBatchNo": b.supplier_batch_no,
            "units": [{"id": u.id, "unitTag": u.unit_tag, "serialNo": u.serial_no} for u in units if u.unit_tag],
            "untagged": sum(1 for u in units if not u.unit_tag),
        })
    return res("Available", {"assetCode": code, "assetName": asset.asset_name,
                             "trackingMode": asset.tracking_mode or "BATCH",
                             "totalFree": f(sum((d(r["free"]) for r in out), Decimal(0))), "batches": out}, 200)

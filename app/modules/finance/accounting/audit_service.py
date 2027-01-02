"""
Accounting health check & reconciliation — READ ONLY.

GET /finance/accounting/posting-audit?project_code=&to_date=

One screen that tells accounts whether the books can be trusted:

  checks    — ledger integrity, unposted / orphan postings, control accounts
              that must clear (GRNC, DCLR, UWIP …), COA mapping problems
  sales     — billing pipeline per project: order → claimed → certified →
              invoiced → received, and revenue actually in the ledger
  purchase  — GRN / SRN received → billed → paid, unbilled receipts (the
              GRN accrual that GRNC must equal)

Nothing here writes. Every figure is recomputed from the documents and the
central ledger, so a mismatch points at a posting or master-data problem,
not at the report.
"""

from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import text

from app.extensions import db


_ACTIVE = "NOT a.is_reversal AND NOT a.is_reversed"
_REQUIRED_CCS = {
    "GRNC": "GRN Clearing — goods received, bill not yet booked",
    "UWIP": "Unbilled revenue (old claim-bill postings)",
    "CAAV": "Advance to vendors",
    "DCLR": "Docket clearing (petty cash awaiting reimbursement)",
    "DSCR": "Discount received", "DSCA": "Discount allowed",
    "ROFE": "Round-off expense", "ROFI": "Round-off income",
}
# Balance-sheet natured accounts that must NOT be P&L-linked
_CONTRACT_ASSET_CCS = ("UWIP", "SAMD", "SNBQ", "SUSW", "SFWN")


def _rows(sql, **params):
    return [dict(r._mapping) for r in db.session.execute(text(sql), params).all()]


def _one(sql, **params):
    return db.session.execute(text(sql), params).scalar()


def _f(v):
    return float(v or 0)


def _check(key, title, status, value=None, detail=None, hint=None):
    return {"key": key, "title": title, "status": status, "value": value,
            "detail": (detail or [])[:100], "detailCount": len(detail or []), "hint": hint}


def _proj(alias, project_code):
    return f" AND {alias}.project_code = :p" if project_code else ""


def _held_and_certified(project_code):
    """Claim rows whose certified qty and qty held on a statement together pass the claim."""
    from app.models.billingMaster import BillingBoqItem, BillingItem, BillingMaster
    from app.models.uncertainAllocation import UncertainAllocationLine
    from app.modules.project_mgmt.custom_billing.uncertain_allocation.held_work import held_on_claims
    B = BillingMaster
    claim_id = db.func.coalesce(B.claim_bill_id, B.id)
    q = db.session.query(claim_id).join(UncertainAllocationLine, UncertainAllocationLine.billing_id == B.id)
    if project_code:
        q = q.filter(B.project_code == project_code)
    held = held_on_claims([r[0] for r in q.distinct()])
    if not held:
        return []
    out = []
    names = {b.id: b for b in B.query.filter(B.id.in_(list(held)))}
    for typ, model in (("item", BillingItem), ("boq", BillingBoqItem)):
        rows = {}
        for cid, sl, mode, code, qty in (
                db.session.query(claim_id, model.sl_no, B.mode, db.func.max(model.item_code), db.func.sum(model.claim_qty))
                .join(model, model.billing_id == B.id)
                .filter(claim_id.in_(list(held)), B.workflow_status == "Approved")
                .group_by(claim_id, model.sl_no, B.mode)):
            rows.setdefault((cid, sl), {"code": code})[mode] = _f(qty)
        for (cid, sl), r in rows.items():
            on_hold, statements = held[cid].get((typ, sl), (0, ()))
            claimed, certified = r.get("sale_claim_bill", 0), r.get("sale_certified_bill", 0)
            if on_hold and (certified + _f(on_hold) > claimed + 0.0001 if claimed >= 0 else certified + _f(on_hold) < claimed - 0.0001):
                out.append({"project_code": names[cid].project_code, "claim_no": names[cid].erp_no,
                            "item_code": r["code"], "claim_qty": claimed, "certified_qty": certified,
                            "held_qty": _f(on_hold), "statements": ", ".join(sorted(statements))})
    return out


def get_posting_audit(params):
    project_code = params.get("project_code") or None
    p = {"p": project_code}
    checks = []

    # ── 1. Ledger integrity ───────────────────────────────────────────────
    tb = _rows(f"""
        SELECT COALESCE(SUM(CASE WHEN l.dr_cr='Dr' THEN l.amount END),0) dr,
               COALESCE(SUM(CASE WHEN l.dr_cr='Cr' THEN l.amount END),0) cr
        FROM accounting_ledger_lines l JOIN accounting_ledger a ON a.id=l.posting_id
        WHERE {_ACTIVE}{_proj('a', project_code)}""", **p)[0]
    diff = _f(tb["dr"]) - _f(tb["cr"])
    checks.append(_check("tb_balanced", "Ledger debits equal credits", "ok" if abs(diff) < 0.005 else "error",
                         round(diff, 2), hint="Every posting must balance; a difference means a broken posting."))

    bad_hdr = _rows(f"""
        SELECT a.id, a.source_type, a.voucher_no, a.total_debit,
               SUM(CASE WHEN l.dr_cr='Dr' THEN l.amount ELSE 0 END) lines_dr,
               SUM(CASE WHEN l.dr_cr='Cr' THEN l.amount ELSE 0 END) lines_cr
        FROM accounting_ledger a JOIN accounting_ledger_lines l ON l.posting_id=a.id
        WHERE {_ACTIVE}{_proj('a', project_code)}
        GROUP BY a.id HAVING SUM(CASE WHEN l.dr_cr='Dr' THEN l.amount ELSE 0 END) <> a.total_debit
            OR SUM(CASE WHEN l.dr_cr='Cr' THEN l.amount ELSE 0 END) <> a.total_credit""", **p)
    checks.append(_check("header_lines", "Posting header totals match their lines",
                         "error" if bad_hdr else "ok", len(bad_hdr), bad_hdr))

    null_cc = _rows(f"""
        SELECT a.source_type, a.voucher_no, l.dr_cr, l.amount, l.narration
        FROM accounting_ledger_lines l JOIN accounting_ledger a ON a.id=l.posting_id
        WHERE {_ACTIVE} AND l.account_type='CC' AND l.cc_id IS NULL{_proj('a', project_code)}""", **p)
    checks.append(_check("null_cc", "CC lines without a CC account", "error" if null_cc else "ok",
                         len(null_cc), null_cc,
                         "Invisible to TB / P&L / BS. Re-post the document (old auto round-off bug)."))

    odd_dates = _rows(f"""
        SELECT a.source_type, a.voucher_no, a.posting_date
        FROM accounting_ledger a
        WHERE {_ACTIVE} AND (a.posting_date < :lo OR a.posting_date > :hi){_proj('a', project_code)}""",
                      lo=date(2015, 1, 1), hi=date.today() + timedelta(days=366), **p)
    checks.append(_check("dates", "Posting dates are plausible", "error" if odd_dates else "ok",
                         len(odd_dates), odd_dates,
                         "Fix the document date (e.g. year typed as 0026) and re-post; such rows fall outside every period filter."))

    fy = _one("SELECT COUNT(*) FROM financial_year")
    checks.append(_check("financial_year", "Financial years are defined", "ok" if fy else "warn", fy,
                         hint="Create FYs so postings carry a financial year and periods can be locked."))

    # ── 2. Coverage: approved but not posted / posted but not approved ───
    from .historical_posting import get_posting_status
    status, _ = get_posting_status()
    pending = [{"sourceType": k, **v} for k, v in (status.get("data") or {}).items() if v.get("pending")]
    checks.append(_check("unposted", "Approved documents missing from the ledger",
                         "error" if pending else "ok", sum(r["pending"] for r in pending), pending,
                         "Run Historical Posting; whatever still fails is listed there with the reason."))

    orphan_sql = []
    for st, table, extra in (
        ("purchase_bill", "purchase_bill_master", ""), ("sale_bill", "sale_bill_master", ""),
        ("grn", "grn_master", ""), ("gin", "gin_master", ""),
        ("bill_payment", "bill_payment_receipt_master", ""), ("journal_entry", "journal_entry_master", ""),
        ("petty_cash_docket", "petty_cash_docket_voucher", ""), ("contra_entry", "contra_entry_master", ""),
        ("sale_receipt_billing", "sale_receipt_billing", ""),
    ):
        orphan_sql.append(f"""SELECT '{st}' AS source_type, a.voucher_no, d.workflow_status
            FROM accounting_ledger a JOIN {table} d ON d.id=a.source_id
            WHERE a.source_type='{st}' AND {_ACTIVE} AND d.workflow_status <> 'Approved'{_proj('a', project_code)}""")
    orphans = _rows(" UNION ALL ".join(orphan_sql), **p)
    checks.append(_check("orphans", "Ledger postings of documents that are no longer approved",
                         "error" if orphans else "ok", len(orphans), orphans,
                         "These still move the books although the document was cancelled / sent back."))

    # ── 3. Control accounts that must clear ───────────────────────────────
    def cc_bal(code, upto=None):
        return _f(_one(f"""
            SELECT COALESCE(SUM(CASE WHEN l.dr_cr='Dr' THEN l.amount ELSE -l.amount END),0)
            FROM accounting_ledger_lines l JOIN accounting_ledger a ON a.id=l.posting_id
            JOIN cc_codes c ON c.id=l.cc_id WHERE {_ACTIVE} AND c.cc_code=:c{_proj('a', project_code)}""",
                       c=code, **p))

    unbilled = _rows(f"""
        SELECT g.grn_no, g.grn_date, g.project_code,
               ROUND(SUM((gi.current_received_qty - COALESCE(b.billed,0)) * COALESCE(oi.rate,0)), 2) AS unbilled_value
        FROM grn_items gi
        JOIN grn_master g ON g.id=gi.grn_id AND g.workflow_status='Approved'
        LEFT JOIN order_items oi ON oi.id=gi.order_item_id
        LEFT JOIN (SELECT bi.grn_item_id, SUM(bi.billing_qty) billed FROM brb_items bi
                   JOIN brb_master bm ON bm.id=bi.brb_id AND bm.workflow_status='Approved'
                   JOIN brr_master br ON br.id=bm.brr_id
                   JOIN purchase_bill_master pb ON pb.brr_id=br.id AND pb.workflow_status='Approved'
                        AND pb.mode NOT ILIKE '%proforma%'
                   GROUP BY bi.grn_item_id) b ON b.grn_item_id=gi.id
        WHERE REPLACE(COALESCE(g.received_category,''),' ','_') IN ('Purchases_Order','With_Out_Purchases_Order'){_proj('g', project_code)}
        GROUP BY g.id HAVING SUM((gi.current_received_qty - COALESCE(b.billed,0)) * COALESCE(oi.rate,0)) > 0.5
        ORDER BY g.grn_date""", **p)
    unbilled_total = round(sum(_f(r["unbilled_value"]) for r in unbilled), 2)
    # goods sent back to the vendor before billing (GIN return: Dr GRNC), less the ones that were billed
    # all the same and came back with a debit note (Cr GRNC)
    returned = _f(_one(f"""
        SELECT COALESCE(SUM(CASE WHEN l.dr_cr='Dr' THEN l.amount ELSE -l.amount END),0) FROM accounting_ledger_lines l
        JOIN accounting_ledger a ON a.id=l.posting_id JOIN cc_codes c ON c.id=l.cc_id AND c.cc_code='GRNC'
        WHERE {_ACTIVE} AND ((a.source_type='gin' AND l.dr_cr='Dr') OR (a.source_type='debit_note' AND l.dr_cr='Cr')){_proj('a', project_code)}""", **p))
    grnc = round(-cc_bal("GRNC"), 2)
    expected_grnc = round(unbilled_total - returned, 2)
    gap = round(grnc - expected_grnc, 2)
    checks.append(_check("grnc", "GRN Clearing equals goods received but not yet billed (less returns)",
                         "ok" if abs(gap) < 1 else "warn",
                         {"ledgerGRNC": grnc, "unbilledGRNs": unbilled_total,
                          "returnedBeforeBilling": round(returned, 2), "difference": gap}, unbilled,
                         "A gap means bills that did not trace their GRN, or GRNs/bills missing from the ledger."))

    # Petty cash cycle: docket (Dr expense / Cr DCLR) → Bulk Docket → its
    # bulk_docket journal (Dr DCLR / Cr staff) → payment. DCLR must equal the
    # approved dockets not yet reimbursed through a journalised Bulk Docket.
    # Site transfers: ITRC = sent by one project, not yet received by the other
    itrc = round(cc_bal("ITRC"), 2)
    has_itrc = bool(_one("SELECT 1 FROM cc_codes WHERE cc_code='ITRC'"))
    in_transit = _rows(f"""
        SELECT a.project_code, a.source_type, a.voucher_no, a.posting_date,
               SUM(CASE WHEN l.dr_cr='Dr' THEN l.amount ELSE -l.amount END) itrc
        FROM accounting_ledger a JOIN accounting_ledger_lines l ON l.posting_id=a.id
        JOIN cc_codes c ON c.id=l.cc_id AND c.cc_code='ITRC'
        WHERE {_ACTIVE}{_proj('a', project_code)}
        GROUP BY a.project_code, a.source_type, a.voucher_no, a.posting_date ORDER BY a.posting_date""", **p)
    checks.append(_check("itrc", "Site transfers: material in transit between projects (ITRC)",
                         ("ok" if abs(itrc) < 1 else "info") if has_itrc else "warn", itrc, in_transit,
                         ("Create system CC ITRC (Inter-project Transfer Clearing) so site transfers move "
                          "cost between projects." if not has_itrc else
                          "Balance = sent by a project but not yet received (GRN) by the other. "
                          "Company-wide it should clear to 0 once every transfer is received.")))

    dclr = round(-cc_bal("DCLR"), 2)
    expected = _f(_one(f"""
        SELECT COALESCE((SELECT SUM(dd.amount) FROM petty_cash_docket_voucher_detail dd
                         JOIN petty_cash_docket_voucher d ON d.id=dd.voucher_id
                         WHERE d.workflow_status='Approved'{_proj('d', project_code)}),0)
             - COALESCE((SELECT SUM(jl.amount) FROM petty_cash_journal_line jl
                         JOIN petty_cash_journal_voucher bv ON bv.id=jl.journal_voucher_id
                         JOIN journal_entry_master je ON je.id=bv.linked_journal_id
                         WHERE je.workflow_status='Approved' AND je.entry_mode='bulk_docket'{_proj('je', project_code)}),0)""",
                         **p))
    gap = round(dclr - expected, 2)
    checks.append(_check("dclr", "Docket Clearing equals dockets not yet reimbursed",
                         "ok" if abs(gap) < 1 else "warn",
                         {"ledgerDCLR": dclr, "unreimbursedDockets": round(expected, 2), "difference": gap},
                         hint="A gap means a docket or bulk-docket journal missing from the ledger. Reimburse "
                              "dockets only through Bulk Docket → its journal; a normal journal for the same "
                              "expense books it twice."))

    from .revenue_policy import revenue_at_invoice, revenue_at_certification, UA_HOLD_FIELDS
    if revenue_at_invoice():
        wip = {c: round(cc_bal(c), 2) for c in _CONTRACT_ASSET_CCS}
        wip = {k: v for k, v in wip.items() if v}
        checks.append(_check("uwip", "Unbilled-revenue / hold accounts are clear (revenue is at invoice)",
                             "warn" if wip else "ok", wip, [{"cc": k, "balance": v} for k, v in wip.items()],
                             "Left over from claim-stage postings — they clear when the ledger is re-posted."))
    if revenue_at_certification():
        # UWIP = certified value − invoiced value of certified work
        certified = _f(_one(f"""
            SELECT COALESCE((SELECT SUM(i.amount) FROM billing_items i JOIN billing_master b ON b.id=i.billing_id
                             WHERE b.mode='sale_certified_bill' AND b.workflow_status='Approved'{_proj('b', project_code)}),0)
                 + COALESCE((SELECT SUM(i.amount) FROM billing_boq_items i JOIN billing_master b ON b.id=i.billing_id
                             WHERE b.mode='sale_certified_bill' AND b.workflow_status='Approved'{_proj('b', project_code)}),0)""",
                            **p))
        invoiced = _f(_one(f"""
            SELECT COALESCE(SUM(i.basic_amount),0) FROM sale_bill_items i
            JOIN sale_bill_master m ON m.id=i.sale_bill_id AND m.workflow_status='Approved'
                 AND m.mode NOT ILIKE '%proforma%'
            LEFT JOIN sale_bill_sources src ON src.id=i.source_id
            JOIN billing_master c ON c.id=COALESCE(src.certified_bill_id, m.certified_bill_id)
                 AND c.mode='sale_certified_bill' AND c.workflow_status='Approved'
            WHERE 1=1{_proj('m', project_code)}""", **p))
        holds_doc = _f(_one(f"""
            SELECT COALESCE(SUM((COALESCE(l.certified_hold_amendment_pending,0) + COALESCE(l.non_boq_items_rate,0)
                                + COALESCE(l.hold_work,0) + COALESCE(l.hold_for_full_work_not_completed,0)) * l.unit_rate),0)
            FROM uncertain_allocation_lines l JOIN uncertain_allocation_master m ON m.id=l.ua_id
            WHERE m.workflow_status='Approved'{_proj('m', project_code)}""", **p))
        # held work since claimed again (or certified the old way)
        released = _f(_one(f"""
            SELECT COALESCE(SUM(r.qty * r.rate),0) FROM uncertified_hold_release r
            JOIN billing_master b ON b.id=r.certified_bill_id AND b.workflow_status='Approved'
            WHERE 1=1{_proj('b', project_code)}""", **p))
        open_holds = holds_doc - released

        # UWIP = certified − invoiced
        uwip = round(cc_bal("UWIP"), 2)
        gap = round(uwip - (certified - invoiced), 2)
        checks.append(_check("uwip", "Unbilled revenue (UWIP) = certified − invoiced",
                             "ok" if abs(gap) < 1 else "warn",
                             {"ledgerUWIP": uwip, "certified": round(certified, 2), "invoiced": round(invoiced, 2),
                              "difference": gap},
                             hint="A gap means a certified bill or invoice missing from the ledger, or an invoice "
                                  "for more than was certified."))
        # UHLD (asset) and hold CCs (revenue) = work still on hold
        from .revenue_policy import UNCERTIFIED_HELD_CC
        uhld = round(cc_bal(UNCERTIFIED_HELD_CC), 2)
        holds_led = round(-sum(cc_bal(c) for c in UA_HOLD_FIELDS.values()), 2)
        ok = abs(uhld - open_holds) < 1 and abs(holds_led - open_holds) < 1
        checks.append(_check("holds", "Uncertified holds: UHLD = SAMD+SNBQ+SUSW+SFWN = statements − claimed again",
                             "ok" if ok else "warn",
                             {"ledgerUHLD": uhld, "ledgerUncertifiedSale": holds_led,
                              "statementHolds": round(holds_doc, 2), "claimedAgain": round(released, 2),
                              "openHolds": round(open_holds, 2)},
                             hint="A gap means a statement, or a claim made from its held work, missing from the ledger."))

    stih = round(cc_bal("STIH"), 2)
    from .closing_stock import closing_stock_active, stock_items
    as_of = None   # stock on hand today
    items = stock_items(as_of, project_code) if closing_stock_active() else []
    counted = round(sum(_f(r["value"]) for r in items), 2)
    if closing_stock_active():
        status = "ok" if abs(stih) < 1 else "warn"
        hint = ("Cost on receipt: material still at site is valued from the stock ledger and shown on "
                "Stock in Hand (STIH) in the Balance Sheet, and as Opening / Closing Stock in the P&L "
                "(fixed-asset items excluded). Nothing is posted to STIH, so its LEDGER balance must stay 0 — "
                "a posting there would count the stock twice. Stock is only as right as the GINs: material "
                "used but never issued on a GIN still shows as stock.")
    else:
        status, hint = "info", "Perpetual: STIH must equal the stock ledger value."
    top = sorted(items, key=lambda r: -r["value"])[:200]
    checks.append(_check("stock", "Closing stock (material at site) counted in P&L and Balance Sheet", status,
                         {"closingStock": counted, "ledgerSTIH": stih, "items": len(items)},
                         [{"item_code": r["itemCode"], "description": r["description"], "project_code": r["projectCode"],
                           "cc": r["ccCode"], "qty": r["qty"], "value": round(_f(r["value"]), 2)} for r in top],
                         hint))

    # Stored running balances (used for WAC on issues) vs the movements
    stale = _rows(f"""
        WITH c AS (
          SELECT id, item_code, project_code, location_id, transaction_date, running_qty, running_value,
                 SUM(quantity) OVER w AS q, SUM(amount) OVER w AS v
          FROM stock_ledger WHERE 1=1{' AND project_code = :p' if project_code else ''}
          WINDOW w AS (PARTITION BY item_id, project_code, location_id ORDER BY transaction_date, id))
        SELECT item_code, project_code, location_id, MIN(transaction_date) AS from_date, COUNT(*) AS entries
        FROM c WHERE ABS(COALESCE(running_qty,0) - q) > 0.001 OR ABS(COALESCE(running_value,0) - v) > 0.5
        GROUP BY item_code, project_code, location_id ORDER BY 4 LIMIT 500""", **p)
    checks.append(_check("stock_running", "Stock ledger running balances (WAC base) match the movements",
                         "ok" if not stale else "warn", {"positions": len(stale)}, stale,
                         "Stale balances come from GRNs / GINs entered with an earlier date before this fix. "
                         "Stock values in reports are summed from movements and stay right; the WAC used for "
                         "future issues needs the balances rebuilt (recalculate_running_balances)."))

    # Budget sections (set in the master by the system): each must still have CCs
    try:
        from app.modules.project_mgmt.contract.budget.service import budget_section_codes
        sections = budget_section_codes()
        empty = [name for name, codes in sections.items() if not codes]
        checks.append(_check("budget_sections", "Budget sections have their CCs (Direct / Project / Employee overhead)",
                             "ok" if not empty else "warn",
                             {name: len(codes) for name, codes in sections.items()},
                             [{"section": n, "ccs": ", ".join(c)} for n, c in sections.items()],
                             ("Empty: " + ", ".join(empty) + ". Put the CCs' P&L sub-group back under the flagged "
                              "sub-group (Material/Service Expenses, Project /Site Expenses, Employee Overhead)."
                              if empty else "CCs follow their P&L sub-group in the CC master.")))
    except Exception as e:   # e.g. migration not run yet
        db.session.rollback()
        checks.append(_check("budget_sections", "Budget sections have their CCs", "warn", None, None, str(e)))

    # Double count: a material bill that charged cost itself although the
    # GRNs it bills were costed by their own posting (GRN → Dr cost / Cr GRNC)
    double = _rows(f"""
        WITH pb AS (
          SELECT a.source_id pb_id, a.voucher_no,
                 SUM(CASE WHEN l.dr_cr='Dr' AND c.cc_code NOT IN ('GRNC','ROFE')
                           AND c.gst_account_type IS NULL THEN l.amount ELSE 0 END) cost_dr,
                 SUM(CASE WHEN l.dr_cr='Dr' AND c.cc_code='GRNC' THEN l.amount ELSE 0 END) grnc_dr
          FROM accounting_ledger a JOIN accounting_ledger_lines l ON l.posting_id=a.id
          JOIN cc_codes c ON c.id=l.cc_id
          WHERE a.source_type='purchase_bill' AND {_ACTIVE}{_proj('a', project_code)}
          GROUP BY a.source_id, a.voucher_no)
        SELECT pb.voucher_no, pb.cost_dr, pb.grnc_dr FROM pb
        JOIN purchase_bill_master m ON m.id=pb.pb_id
        JOIN brr_master b ON b.id=m.brr_id AND COALESCE(b.order_type,'GRN')='GRN'
        WHERE pb.grnc_dr = 0 AND pb.cost_dr > 1 AND EXISTS (
          SELECT 1 FROM brb_master bm JOIN brb_items bi ON bi.brb_id=bm.id
          JOIN accounting_ledger g ON g.source_type='grn' AND g.source_id=bi.grn_id
               AND NOT g.is_reversal AND NOT g.is_reversed
          WHERE bm.brr_id=b.id AND bm.workflow_status='Approved')""", **p)
    checks.append(_check("double_cost", "No material cost counted twice (GRN and its purchase bill)",
                         "error" if double else "ok", len(double), double,
                         "These bills were posted before their GRNs by an older historical posting. "
                         "Delete the ledger and re-post."))

    # Claim → certified: a claim line can never be certified beyond its qty
    # (otherwise the uncertified-statement difference goes negative)
    over_cert = _rows(f"""
        WITH c AS (SELECT b.id claim_id, b.erp_no claim_no, b.project_code, t.typ, t.sl_no, t.item_code, t.qty
                   FROM billing_master b
                   JOIN (SELECT billing_id, 'item' typ, sl_no, item_code, claim_qty qty FROM billing_items
                         UNION ALL SELECT billing_id, 'boq', sl_no, item_code, claim_qty FROM billing_boq_items) t
                     ON t.billing_id=b.id
                   WHERE b.mode='sale_claim_bill' AND b.workflow_status='Approved'{_proj('b', project_code)}),
             z AS (SELECT b.claim_bill_id claim_id, t.typ, t.sl_no, SUM(t.qty) qty,
                          string_agg(DISTINCT b.erp_no, ', ') bills
                   FROM billing_master b
                   JOIN (SELECT billing_id, 'item' typ, sl_no, claim_qty qty FROM billing_items
                         UNION ALL SELECT billing_id, 'boq', sl_no, claim_qty FROM billing_boq_items) t
                     ON t.billing_id=b.id
                   WHERE b.mode='sale_certified_bill' AND b.workflow_status NOT IN ('Rejected','Cancelled')
                   GROUP BY 1,2,3)
        SELECT c.project_code, c.claim_no, c.item_code, c.qty claim_qty, z.qty certified_qty, z.bills
        FROM c JOIN z ON z.claim_id=c.claim_id AND z.typ=c.typ AND z.sl_no=c.sl_no
        WHERE (c.qty >= 0 AND z.qty > c.qty + 0.0001) OR (c.qty < 0 AND z.qty < c.qty - 0.0001) ORDER BY 1, 2""", **p)
    checks.append(_check("over_certified", "No claim line certified beyond its claimed qty",
                         "warn" if over_cert else "ok", len(over_cert), over_cert,
                         "Entered before the limit existed. Reback the certified bill and reduce the qty, "
                         "or amend the claim. New bills are blocked from exceeding the claim."))

    # Work a statement holds, certified on its old claim as well: revenue twice
    twice = _held_and_certified(project_code)
    checks.append(_check("held_and_certified", "No held work is also certified on its old claim",
                         "warn" if twice else "ok", len(twice), twice,
                         "The same work is in Uncertified Sale and in certified revenue. Send the statement back and "
                         "reduce the hold, or reduce the certified bill. New bills are blocked."))

    # ── 4. Chart-of-accounts mapping ──────────────────────────────────────
    missing = [{"cc": c, "purpose": d} for c, d in _REQUIRED_CCS.items()
               if not _one("SELECT 1 FROM cc_codes WHERE cc_code=:c", c=c)]
    checks.append(_check("required_ccs", "System accounts used by the posting rules exist",
                         "error" if missing else "ok", len(missing), missing,
                         "Create these in CC Code master: documents that need them cannot be approved."))

    cost_on_bs = _rows(f"""
        SELECT c.cc_code, c.cc_name, g.group_name, a.source_type,
               ROUND(SUM(CASE WHEN l.dr_cr='Dr' THEN l.amount ELSE -l.amount END),2) net
        FROM accounting_ledger_lines l JOIN accounting_ledger a ON a.id=l.posting_id
        JOIN cc_codes c ON c.id=l.cc_id LEFT JOIN group_master g ON g.id=c.group_id
        WHERE {_ACTIVE} AND NOT COALESCE(c.pl_linked,false) AND g.group_name ILIKE 'liab%'
          AND l.dr_cr='Dr' AND l.source_line_id IS NOT NULL
          AND a.source_type IN ('purchase_bill','petty_cash_docket','payment_voucher','grn','gin'){_proj('a', project_code)}
        GROUP BY c.cc_code, c.cc_name, g.group_name, a.source_type""", **p)
    checks.append(_check("cost_on_liability", "Costs booked to accounts that are not P&L-linked",
                         "warn" if cost_on_bs else "ok", len(cost_on_bs), cost_on_bs,
                         "Link these CCs to a P&L expense group (cc master: P&L linked + P&L group) "
                         "or the cost never reaches the P&L."))

    from .revenue_policy import revenue_at_certification as _rac, UA_HOLD_FIELDS as _HOLDS
    if _rac():
        # UWIP is the unbilled-revenue ASSET — linked to P&L it would cancel the
        # revenue booked against it. The hold CCs are the revenue: they must be
        # P&L income (Revenue › Uncertified Sale).
        uwip_pl = _rows("""SELECT c.cc_code, c.cc_name FROM cc_codes c WHERE c.cc_code='UWIP' AND c.pl_linked""")
        holds_bad = _rows("""
            SELECT c.cc_code, c.cc_name, c.pl_linked, pg.pl_section FROM cc_codes c
            LEFT JOIN group_master pg ON pg.id=c.pl_group_id
            WHERE c.cc_code = ANY(:codes) AND (NOT COALESCE(c.pl_linked,false) OR COALESCE(pg.pl_section,'') <> 'Income')""",
                          codes=list(_HOLDS.values()))
        uhld_bad = _rows("""SELECT 'UHLD' cc_code, 'missing or P&L-linked' problem
                            WHERE NOT EXISTS (SELECT 1 FROM cc_codes WHERE cc_code='UHLD' AND NOT COALESCE(pl_linked,false))""")
        bad = uwip_pl + holds_bad + uhld_bad
        checks.append(_check("misnatured", "UWIP and UHLD are Balance-Sheet assets; hold CCs are P&L income",
                             "error" if bad else "ok", len(bad), bad,
                             "CC master: UWIP and UHLD → 'Also in Profit & Loss' OFF (UHLD must exist). "
                             "SAMD / SNBQ / SUSW / SFWN → ON, P&L group Revenue › Uncertified Sale."))
    else:
        # Unbilled-revenue / hold CCs are P&L-linked to Revenue > Uncertified Sale
        # by design (management view). Under revenue-at-invoice nothing posts to
        # them, so this only matters if one carries a balance (e.g. a manual JE).
        misnatured = _rows(f"""
            SELECT c.cc_code, c.cc_name, pg.group_name pl_group,
                   ROUND(SUM(CASE WHEN l.dr_cr='Dr' THEN l.amount ELSE -l.amount END),2) balance
            FROM cc_codes c LEFT JOIN group_master pg ON pg.id=c.pl_group_id
            JOIN accounting_ledger_lines l ON l.cc_id=c.id
            JOIN accounting_ledger a ON a.id=l.posting_id
            WHERE {_ACTIVE} AND c.pl_linked AND c.cc_code = ANY(:codes){_proj('a', project_code)}
            GROUP BY c.cc_code, c.cc_name, pg.group_name
            HAVING SUM(CASE WHEN l.dr_cr='Dr' THEN l.amount ELSE -l.amount END) <> 0""",
                           codes=list(_CONTRACT_ASSET_CCS), **p)
        checks.append(_check("misnatured", "Unbilled-revenue / hold accounts carry no balance",
                             "warn" if misnatured else "ok", len(misnatured), misnatured,
                             "Revenue is booked at the Sale Invoice; a balance here changes P&L revenue. "
                             "Old claim / statement postings clear on re-post."))

    rev_cc = _rows(f"""
        SELECT DISTINCT i.cc_code FROM sale_bill_items i
        JOIN sale_bill_master m ON m.id=i.sale_bill_id AND m.workflow_status='Approved'
        LEFT JOIN cc_codes c ON c.cc_code=i.cc_code
        LEFT JOIN group_master pg ON pg.id=c.pl_group_id
        WHERE (c.id IS NULL OR NOT COALESCE(c.pl_linked,false) OR COALESCE(pg.pl_section,'') <> 'Income'){_proj('m', project_code)}""",
                    **p)
    checks.append(_check("revenue_ccs", "Sale invoice rows use income accounts",
                         "error" if rev_cc else "ok", len(rev_cc), rev_cc))

    neg_stock = _rows(f"""
        SELECT s.project_code project, MAX(s.item_code) item, COALESCE(s.location_id,'(no location)') location,
               SUM(s.quantity) qty, ROUND(SUM(s.amount),2) value
        FROM stock_ledger s WHERE 1=1{_proj('s', project_code)}
        GROUP BY s.project_code, s.item_id, s.location_id
        HAVING SUM(s.quantity) < 0 ORDER BY 1, 2""", **p)
    checks.append(_check("negative_stock", "No item is below zero at any store location",
                         "warn" if neg_stock else "ok", len(neg_stock), neg_stock,
                         "Material was issued from a location that did not hold it, so the closing stock of the "
                         "other location is too high. Cancel that GIN and issue it from the right location."))

    # ── 5. Pipelines (memo — what has happened commercially vs in the books)
    sales = _rows(f"""
        WITH so AS (SELECT project_code, SUM(total_amount) v FROM og_sale_order_master
                    WHERE workflow_status='Approved' AND status='Active' GROUP BY 1),
             bm AS (SELECT project_code,
                      SUM(CASE WHEN mode='sale_claim_bill' THEN this_bill_claim
                               - (SELECT COALESCE(SUM(r.qty * r.rate), 0) FROM uncertified_hold_release r
                                  WHERE r.certified_bill_id = billing_master.id) END) claimed,
                      SUM(CASE WHEN mode='sale_certified_bill' THEN this_bill_claim END) certified
                    FROM billing_master WHERE workflow_status='Approved' GROUP BY 1),
             sb AS (SELECT project_code, SUM(basic_amount) basic, SUM(total_invoice_amount) total
                    FROM sale_bill_master WHERE workflow_status='Approved'
                      AND mode NOT ILIKE '%proforma%' GROUP BY 1),
             rc AS (SELECT project_code, SUM(total_invoice_amount) v FROM sale_receipt_billing
                    WHERE workflow_status='Approved' GROUP BY 1),
             rev AS (SELECT a.project_code,
                       SUM(CASE WHEN l.dr_cr='Cr' THEN l.amount ELSE -l.amount END) v
                     FROM accounting_ledger_lines l JOIN accounting_ledger a ON a.id=l.posting_id
                     JOIN cc_codes c ON c.id=l.cc_id JOIN group_master pg ON pg.id=c.pl_group_id
                     WHERE {_ACTIVE} AND c.pl_linked AND pg.pl_section='Income'
                       AND c.cc_code <> ALL(:wip)
                       AND UPPER(c.cc_code) IN (
                           SELECT UPPER(cc_code) FROM sale_bill_items WHERE cc_code IS NOT NULL
                           UNION SELECT UPPER(cc_code) FROM og_sale_order_items WHERE cc_code IS NOT NULL
                           UNION SELECT UPPER(cc_code) FROM og_sale_order_boq_items WHERE cc_code IS NOT NULL)
                     GROUP BY 1)
        SELECT p.project_code,
               COALESCE(so.v,0) sale_order, COALESCE(bm.claimed,0) claimed, COALESCE(bm.certified,0) certified,
               COALESCE(sb.basic,0) invoiced_basic, COALESCE(sb.total,0) invoiced_total,
               COALESCE(rc.v,0) received, COALESCE(rev.v,0) revenue_in_ledger
        FROM (SELECT project_code FROM so UNION SELECT project_code FROM bm UNION SELECT project_code FROM sb) p
        LEFT JOIN so ON so.project_code=p.project_code LEFT JOIN bm ON bm.project_code=p.project_code
        LEFT JOIN sb ON sb.project_code=p.project_code LEFT JOIN rc ON rc.project_code=p.project_code
        LEFT JOIN rev ON rev.project_code=p.project_code
        WHERE 1=1{' AND p.project_code = :p' if project_code else ''} ORDER BY 1""",
                  wip=list(_CONTRACT_ASSET_CCS), **p)
    for r in sales:
        for k in list(r):
            if k != "project_code":
                r[k] = round(_f(r[k]), 2)
        r["certified_not_invoiced"] = round(r["certified"] - r["invoiced_basic"], 2)
        r["claimed_not_certified"] = round(r["claimed"] - r["certified"], 2)
        r["receivable"] = round(r["invoiced_total"] - r["received"], 2)
    # Revenue basis follows the policy: certified value (revenue at
    # certification) or invoiced value (revenue at invoice)
    from .revenue_policy import revenue_at_certification as _rac2
    basis_key, basis_label = ("certified", "certified value") if _rac2() else ("invoiced_basic", "invoiced value")
    for r in sales:
        r["revenue_vs_basis"] = round(r["revenue_in_ledger"] - r[basis_key], 2)
    rev_gap = [r for r in sales if abs(r["revenue_vs_basis"]) > 1]
    checks.append(_check("revenue_tie", f"Revenue in the ledger equals {basis_label} (per project)",
                         "warn" if rev_gap else "ok", len(rev_gap),
                         [{"project": r["project_code"], "revenue": r["revenue_in_ledger"],
                           basis_label: r[basis_key], "gap": r["revenue_vs_basis"]} for r in rev_gap],
                         "Gaps come from bills missing from the ledger, invoices without a certified bill, "
                         "credit notes or journals to revenue."))

    purchase = _rows(f"""
        WITH grn AS (SELECT g.project_code, SUM(gi.current_received_qty*COALESCE(oi.rate,0)) v
                     FROM grn_items gi JOIN grn_master g ON g.id=gi.grn_id AND g.workflow_status='Approved'
                     LEFT JOIN order_items oi ON oi.id=gi.order_item_id
                     WHERE REPLACE(COALESCE(g.received_category,''),' ','_') IN ('Purchases_Order','With_Out_Purchases_Order')
                     GROUP BY 1),
             srn AS (SELECT s.project_code, SUM(si.current_received_qty*COALESCE(pi.rate,0)) v
                     FROM srn_items si JOIN srn_master s ON s.id=si.srn_id AND s.workflow_status='Approved'
                     LEFT JOIN pw_order_items pi ON pi.id=si.pw_order_item_id GROUP BY 1),
             pb AS (SELECT m.project_code,
                      SUM(CASE WHEN b.order_type='SRN' THEN m.basic_amount ELSE 0 END) service_billed,
                      SUM(CASE WHEN COALESCE(b.order_type,'GRN')<>'SRN' THEN m.basic_amount ELSE 0 END) material_billed,
                      SUM(m.total_invoice_amount) billed_total
                    FROM purchase_bill_master m LEFT JOIN brr_master b ON b.id=m.brr_id
                    WHERE m.workflow_status='Approved' AND m.mode NOT ILIKE '%proforma%' GROUP BY 1),
             pay AS (SELECT project_code, SUM(total_invoice_amount) v FROM bill_payment_receipt_master
                     WHERE workflow_status='Approved' GROUP BY 1)
        SELECT p.project_code, COALESCE(grn.v,0) grn_received, COALESCE(pb.material_billed,0) material_billed,
               COALESCE(srn.v,0) srn_received, COALESCE(pb.service_billed,0) service_billed,
               COALESCE(pb.billed_total,0) billed_incl_gst, COALESCE(pay.v,0) paid
        FROM (SELECT project_code FROM grn UNION SELECT project_code FROM srn UNION SELECT project_code FROM pb) p
        LEFT JOIN grn ON grn.project_code=p.project_code LEFT JOIN srn ON srn.project_code=p.project_code
        LEFT JOIN pb ON pb.project_code=p.project_code LEFT JOIN pay ON pay.project_code=p.project_code
        WHERE 1=1{' AND p.project_code = :p' if project_code else ''} ORDER BY 1""", **p)
    for r in purchase:
        for k in list(r):
            if k != "project_code":
                r[k] = round(_f(r[k]), 2)
        r["services_unbilled"] = round(r["srn_received"] - r["service_billed"], 2)

    summary = {s: sum(1 for c in checks if c["status"] == s) for s in ("ok", "info", "warn", "error")}
    return {"message": "OK", "data": {
        "projectCode": project_code, "summary": summary, "checks": checks,
        "salesPipeline": sales, "purchasePipeline": purchase,
    }}, 200

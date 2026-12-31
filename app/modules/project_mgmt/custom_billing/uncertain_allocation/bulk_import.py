"""
Bulk Uncertified Statement (Uncertain Allocation) import — one Excel sheet.

One row = one justification line. Rows are grouped into statements by
UA Ref (any text the user picks; it is not saved), with UA Date and Remarks
repeated on the rows of a statement.

Each row names an Approved Claim Bill (ERP No like CLM001, or its Bill No; the
ERP No of one of its certified bills works too, as in older files) and points at
one of that claim's lines (SL No / Item Code / Item Name, Item
Type for BOQ vs Non-BOQ). It fills the columns the form lets the user edit:
the five justification quantities (can be negative, like the form) and Remarks.
Every line of each claim named in a statement is saved — lines not in the file
get 0 — exactly like picking that claim in the form.

Saving goes through the normal `create_ua` with the payload the form posts.
Statements are saved as Draft, each in its own transaction; a statement with
any bad row is not saved. Justifications that don't add up to the difference
are a warning, as in the form.

Endpoints (see routes.py):
  GET  /project-mgmt/uncertain-allocation/bulk/reference?projectCode → claim bills
  POST /project-mgmt/uncertain-allocation/bulk/validate              → dry run
  POST /project-mgmt/uncertain-allocation/bulk/import                → create Drafts
"""

from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import func

from app.extensions import db
from app.response import res
from app.alias_helper import get_approval_module
from app.models.billingMaster import BillingMaster
from app.models.project import Project
from app.modules.work_flow import is_creator
from app.modules.project_mgmt.custom_billing.bulk_common import (
    s as _s, key as _key, ref as _ref, parse_date, fmt_date, num, match_line,
)

MODULE = "sale_claim_bill"          # same creator check as create_ua
CLAIM = "sale_claim_bill"
MAX_ROWS = 5000
_TWO = Decimal("0.01")

# Excel column key → form / payload field
JUSTIFICATIONS = (
    ("overBilling",   "overBillingCalculationMistake",  "Over Billing / Calculation Mistake"),
    ("certifiedHold", "certifiedHoldAmendmentPending",  "Certified Hold / Amendment Pending"),
    ("nonBoqRate",    "nonBoqItemsRate",                "Non-BOQ Items Rate"),
    ("holdWork",      "holdWork",                       "Hold Work"),
    ("holdFullWork",  "holdForFullWorkNotCompleted",    "Hold for Full Work Not Completed"),
)


def _q2(d):
    return d.quantize(_TWO, rounding=ROUND_HALF_UP)


# ── claim bill + its lines (as the form loads them) ──────────────

def _find_claim(project_code, typed):
    """→ (approved claim bill | None, error | None). Also takes the ERP No of one of its certified bills."""
    t = _s(typed).upper()
    base = BillingMaster.query.filter(BillingMaster.project_code == project_code)
    b = base.filter(func.upper(func.trim(BillingMaster.erp_no)) == t).first()
    if b and b.claim_bill_id:
        b = BillingMaster.query.get(b.claim_bill_id)
    if not b:
        hits = base.filter(BillingMaster.mode == CLAIM, func.upper(func.trim(BillingMaster.billing_no)) == t).all()
        approved = [h for h in hits if h.workflow_status == "Approved"]
        if len(approved) > 1:
            return None, (f"Bill No '{typed}' is on {len(approved)} claim bills "
                          f"({', '.join(h.erp_no for h in approved)}) — use the ERP No")
        b = (approved or hits or [None])[0]
    if not b:
        return None, f"Claim Bill '{typed}' is not in this project"
    if b.workflow_status != "Approved":
        return None, f"Claim Bill {b.erp_no} is {b.workflow_status} — only Approved bills can be used"
    return b, None


def _load_bill(project_code, typed, cache):
    k = _s(typed).upper()
    if k in cache:
        return cache[k]
    from app.modules.project_mgmt.custom_billing.uncertain_allocation.service import get_claim_bill_items
    b, err = _find_claim(project_code, typed)
    if err:
        out = (None, err)
    else:
        body, code = get_claim_bill_items(b.id)
        if code != 200:
            out = (None, body.get("message"))
        else:
            d = body["data"]
            lines = [{
                "type":            "boq" if it["itemType"] == "boq_item" else "non-boq",
                "slNo":            it.get("boqSlNo"),
                "itemCode":        it.get("itemCode") or "",
                "itemName":        (it.get("itemName") or "").strip(),
                "raw":             it,
            } for it in d.get("items") or []]
            out = ({"id": b.id, "erpNo": b.erp_no, "billNo": b.billing_no,
                    "ogSaleOrderId": d.get("ogSaleOrderId"), "erpDocNumber": d.get("erpDocNumber") or "",
                    "orderTitle": d.get("orderTitle") or "", "orderNo": d.get("orderNo") or "",
                    "lines": lines}, None)
    cache[k] = out
    return out


def _form_line(bill, ln, row=None):
    """One payload line — same fields the form's handleBillSelect + buildPayload send."""
    it = ln["raw"]
    out = {
        "billingId":         bill["id"],
        "billingNo":         bill.get("billNo") or "",
        "ogSaleOrderId":     bill["ogSaleOrderId"],
        "erpDocNumber":      bill["erpDocNumber"],
        "orderTitle":        bill["orderTitle"],
        "ogSaleOrderItemId": it.get("billingItemId"),
        "itemType":          it.get("itemType"),
        "boqSlNo":           it.get("boqSlNo"),
        "itemCode":          it.get("itemCode") or "",
        "itemName":          (it.get("itemName") or "").strip(),
        "itemNameDesc":      (it.get("itemNameDesc") or "").strip(),
        "unit":              it.get("unit") or "",
        "ogBOQQty":          float(it.get("orderQty") or 0),
        "boqQty":            float(it.get("claimQty") or 0),
        "unitRate":          float(it.get("unitRate") or 0),
        "certifiedAmount":   float(it.get("certifiedAmount") or 0),
        "remarks":           None,
    }
    for _, field, _ in JUSTIFICATIONS:
        out[field] = float(row["_j"][field]) if row else 0
    if row and row.get("lineRemarks"):
        out["remarks"] = row["lineRemarks"]
    return out


# ── validation ───────────────────────────────────────────────────

def _row_out(raw):
    r = {
        "rowNo":         raw.get("rowNo"),
        "claimBill":     _ref(raw.get("claimBill")),
        "itemType":      _s(raw.get("itemType")),
        "slNo":          _ref(raw.get("slNo")),
        "itemCode":      _s(raw.get("itemCode")),
        "itemName":      _s(raw.get("itemName")),
        "lineRemarks":   _s(raw.get("lineRemarks")),
        "errors":        [],
        "warnings":      [],
        "errorFields":   [],
    }
    for col, _, _ in JUSTIFICATIONS:
        r[col] = _s(raw.get(col))
    return r


def _validate(rows_raw, project):
    cache = {}
    groups, orphans = {}, []
    for raw in rows_raw:
        g = _ref(raw.get("uaRef"))
        if not g:
            orphans.append({**_row_out(raw), "errors": ["UA Ref is required"], "errorFields": ["uaRef"]})
            continue
        groups.setdefault(g.upper(), []).append(raw)

    docs = []
    for raws in groups.values():
        d = {"ref": _ref(raws[0].get("uaRef")), "rowNos": [r.get("rowNo") for r in raws],
             "errors": [], "warnings": [], "errorFields": []}

        def bad(field, msg, d=d):
            d["errors"].append(msg)
            if field and field not in d["errorFields"]:
                d["errorFields"].append(field)

        for col, label in (("uaDate", "UA Date"), ("remarks", "Remarks")):
            val, first_row = "", None
            for r in raws:
                v = _s(r.get(col))
                if not v:
                    continue
                if not val:
                    val, first_row = v, r.get("rowNo")
                elif (parse_date(v) != parse_date(val)) if col == "uaDate" else (v != val):
                    bad(col, f"{label} differs between row {first_row} ('{val}') and row {r.get('rowNo')} ('{v}')")
                    break
            d[col] = val
        if not d["uaDate"]:
            bad("uaDate", "UA Date is required")
        else:
            ud = parse_date(d["uaDate"])
            if not ud:
                bad("uaDate", f"UA Date '{d['uaDate']}' is not a valid date (use DD-MM-YYYY)")
            else:
                d["uaDate"] = fmt_date(ud)

        bills, items, taken = [], [], {}
        for raw in raws:
            it = _row_out(raw)

            def ibad(field, msg, it=it):
                it["errors"].append(msg)
                it["errorFields"].append(field)

            bill = None
            if not it["claimBill"]:
                ibad("claimBill", "Claim Bill is required")
            else:
                bill, err = _load_bill(project.project_code, it["claimBill"], cache)
                if err:
                    ibad("claimBill", err)
                else:
                    if all(b["id"] != bill["id"] for b in bills):
                        bills.append(bill)
                    it["claimBill"] = bill["erpNo"]

            if bill:
                idx, err, field = match_line(raw, bill["lines"], "claim bill")
                if err:
                    ibad(field, err)
                elif (bill["id"], idx) in taken:
                    ibad("itemCode", f"Same line as row {taken[(bill['id'], idx)]}")
                else:
                    taken[(bill["id"], idx)] = raw.get("rowNo")
                    ln = bill["lines"][idx]
                    raw_it = ln["raw"]
                    it.update({"_bill": bill["id"], "_line": idx, "slNo": ln["slNo"],
                               "itemType": "BOQ" if ln["type"] == "boq" else "Non-BOQ",
                               "itemCode": ln["itemCode"], "itemName": ln["itemName"],
                               "unit": raw_it.get("unit") or "",
                               "unitRate": float(raw_it.get("unitRate") or 0),
                               "difference": float(raw_it.get("difference") or 0)})

            j, total_qty = {}, Decimal("0")
            for col, field, label in JUSTIFICATIONS:
                n, err = num(raw.get(col), label, required=False, allow_negative=True)
                if err:
                    ibad(col, err)
                n = n or Decimal("0")
                j[field] = n
                total_qty += n
            it["_j"] = j
            if "_line" in it and not it["errors"]:
                rate = Decimal(str(it["unitRate"] or 0))
                diff = Decimal(str(it["difference"] or 0))
                justified = total_qty * rate
                it["justifiedAmount"] = float(_q2(justified))
                if abs(justified - diff) >= Decimal("0.01"):
                    it["warnings"].append(
                        f"Justification {float(_q2(justified)):,.2f} does not match the difference {float(diff):,.2f}")
            items.append(it)

        bad_items = sum(1 for i in items if i["errors"])
        if bad_items:
            bad(None, f"{bad_items} row{' needs' if bad_items == 1 else 's need'} correction")

        all_lines = sum(len(b["lines"]) for b in bills)
        d.update({
            "items":           items,
            "itemCount":       len(items),
            "lineCount":       all_lines,
            "claimBills":      [b["erpNo"] for b in bills],
            "totalClaim":      round(sum(float(ln["raw"].get("claimAmount") or 0) for b in bills for ln in b["lines"]), 2),
            "totalCertified":  round(sum(float(ln["raw"].get("certifiedAmount") or 0) for b in bills for ln in b["lines"]), 2),
            "_bills":          bills,
        })
        d["totalDifference"] = round(d["totalClaim"] - d["totalCertified"], 2)
        d["valid"] = not d["errors"]
        docs.append(d)
    return docs, orphans


def _clean(i):
    return {k: v for k, v in i.items() if not k.startswith("_")}


def _public(doc):
    out = _clean(doc)
    out["items"] = [_clean(i) for i in doc["items"]]
    return out


def _summary(docs, orphans):
    valid = [d for d in docs if d["valid"]]
    return {
        "totalDocs":   len(docs),
        "validDocs":   len(valid),
        "invalidDocs": len(docs) - len(valid),
        "totalRows":   sum(d["itemCount"] for d in docs) + len(orphans),
        "orphanRows":  len(orphans),
    }


def _precheck(data, user_id, need_rows=True):
    project_code = data.get("projectCode")
    if not project_code:
        return None, None, res("projectCode required", [], 400)
    project = Project.query.filter_by(project_code=project_code).first()
    if not project:
        return None, None, res("Project not found", [], 404)
    if not is_creator(project_code, get_approval_module(MODULE), user_id):
        return None, None, res("You are not authorised to create uncertain allocation", [], 403)
    if not need_rows:
        return project, None, None
    rows = data.get("rows") or []
    if not isinstance(rows, list):
        return None, None, res("rows must be a list", [], 400)
    if not rows:
        return None, None, res("No rows found in the file", [], 400)
    if len(rows) > MAX_ROWS:
        return None, None, res(f"Too many rows ({len(rows)}). Max {MAX_ROWS} per upload — split the file.", [], 400)
    return project, rows, None


# ══════════════════════════════════════════════════════════════════
# PUBLIC
# ══════════════════════════════════════════════════════════════════

def get_bulk_ua_reference(data, user_id):
    try:
        from app.modules.project_mgmt.custom_billing.uncertain_allocation.service import _certified_claims
        project, _, err = _precheck(data, user_id, need_rows=False)
        if err:
            return err
        bills = (BillingMaster.query
                 .filter_by(project_code=project.project_code, mode=CLAIM, workflow_status="Approved")
                 .filter(BillingMaster.id.in_(_certified_claims()))
                 .order_by(BillingMaster.id.desc()).all())
        return res("Reference data fetched", {"claimBills": [
            {"erpNo": b.erp_no, "billNo": b.billing_no, "saleOrderNo": b.og_sale_order_erp_no,
             "date": fmt_date(b.billing_date)}
            for b in bills
        ]}, 200)
    except Exception as e:
        return res(str(e), [], 500)


def validate_bulk_ua(data, user_id):
    try:
        project, rows, err = _precheck(data, user_id)
        if err:
            return err
        docs, orphans = _validate(rows, project)
        return res("Validated", {
            "summary":    _summary(docs, orphans),
            "docs":       [_public(d) for d in docs],
            "orphanRows": [_clean(o) for o in orphans],
        }, 200)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def import_bulk_ua(data, user_id):
    try:
        project, rows, err = _precheck(data, user_id)
        if err:
            return err
        docs, orphans = _validate(rows, project)
        from app.modules.project_mgmt.custom_billing.uncertain_allocation.service import create_ua

        created, failed = [], []
        for d in docs:
            if not d["valid"]:
                failed.append(_public(d))
                continue
            by_line = {(i["_bill"], i["_line"]): i for i in d["items"] if "_line" in i}
            lines = [_form_line(b, ln, by_line.get((b["id"], idx)))
                     for b in d["_bills"] for idx, ln in enumerate(b["lines"])]
            body, code = create_ua({
                "projectCode": project.project_code,
                "uaDate":      d["uaDate"],
                "remarks":     d["remarks"] or None,
                "lines":       lines,
            }, user_id)
            if code != 201:
                db.session.rollback()
                d["valid"] = False
                d["errors"] = d["errors"] + [f"Could not save: {body.get('message')}"]
                failed.append(_public(d))
                continue
            r = body.get("data") or {}
            created.append({
                "ref":            d["ref"],
                "id":             r.get("uaId"),
                "uaNo":           r.get("uaNo"),
                "uaDate":         d["uaDate"],
                "claimBills":     d["claimBills"],
                "lineCount":      len(lines),
                "totalDifference": d["totalDifference"],
                "workflowStatus": "Draft",
            })

        msg = f"{len(created)} uncertified statement{'' if len(created) == 1 else 's'} created as Draft"
        if failed or orphans:
            msg += f", {len(failed)} need correction"
        return res(msg, {
            "created":    created,
            "failed":     failed,
            "orphanRows": [_clean(o) for o in orphans],
            "summary":    {"createdCount": len(created), "failedCount": len(failed)},
        }, 200)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)

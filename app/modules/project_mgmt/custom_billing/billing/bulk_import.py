"""
Bulk Sale Claim / Sale Certified bill import — one Excel sheet.

Same flow as the Sale Order / GRN bulk uploads: the frontend parses the
workbook into plain rows (headers matched loosely) and posts them here.

One row = one item line. Header columns repeat on every row of a bill and
rows are grouped into bills by:

  Sale Claim      → Bill No          (+ Bill Date, Sale Order No, Job Location, Note)
  Sale Certified  → Claim Bill       (ERP No like CLM001, or its Bill No)
                                     (+ Bill Date, Job Location, Note)

Lines are not typed in: the bill's lines are the Sale Order's lines (claim) or
the approved Claim Bill's lines (certified), exactly as the form loads them.
Each row points at one of those lines (SL No / Item Code / Item Name, Item Type
to tell BOQ and Non-BOQ apart) and fills the columns the form lets the user
edit: Claim Qty or Certified Qty, and GST %. Lines not in the file are saved
with qty 0 (user's rule, Dec 2026) so the Certification Statement stays whole.

Saving goes through the normal `create_billing`, with the same payload the
form posts, so numbering, pre-certified amounts, rates and permission checks
are identical. Bills are saved as Draft, each in its own transaction; a bill
with any bad row is not saved (no half bills).

Endpoints (see routes.py), `mode` = sale_claim_bill | sale_certified_bill:
  GET  /project-mgmt/billing/bulk/reference?projectCode&mode → pick lists
  POST /project-mgmt/billing/bulk/validate                   → dry run
  POST /project-mgmt/billing/bulk/import                     → create Drafts
"""

import json
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import func

from app.extensions import db
from app.response import res
from app.models.billingMaster import BillingMaster
from app.models.ogSaleOrder import OgSaleOrderMaster
from app.models.project import Project
from app.models.project_location import ProjectLocation
from app.modules.work_flow import is_creator
from app.modules.project_mgmt.custom_billing.bulk_common import (
    s as _s, key as _key, ref as _ref, parse_date, fmt_date, num, match_line,
)

CLAIM, CERT = "sale_claim_bill", "sale_certified_bill"
MAX_ROWS = 5000
_TWO = Decimal("0.01")

# per mode: group column, its label, qty column, its label, words for messages
_CFG = {
    CLAIM: {"group": "billNo", "groupLabel": "Bill No", "qty": "claimQty", "qtyLabel": "Claim Qty",
            "doc": "claim bill", "parent": "Sale Order"},
    CERT:  {"group": "claimBill", "groupLabel": "Claim Bill", "qty": "certifiedQty",
            "qtyLabel": "Certified Qty", "doc": "certified bill", "parent": "Claim Bill"},
}


def beyond(qty, limit):
    """More than the parent line has, or more negative than it."""
    limit = Decimal(str(limit or 0))
    return qty > limit if limit >= 0 else qty < limit


def _q2(d):
    return d.quantize(_TWO, rounding=ROUND_HALF_UP)


class _FormRequest:
    """Just enough of a Flask request for create_billing(req, user_id)."""
    def __init__(self, form):
        self.form = form
        self.files = {}


# ── parents ──────────────────────────────────────────────────────

def _find_sale_order(project_code, typed):
    """ERP No (OSO001) first, then the customer Order No if it is unique."""
    t = _s(typed).upper()
    base = OgSaleOrderMaster.query.filter(OgSaleOrderMaster.project_code == project_code)
    so = base.filter(func.upper(func.trim(OgSaleOrderMaster.erp_no)) == t).first()
    if so:
        return so, None
    by_no = base.filter(func.upper(func.trim(OgSaleOrderMaster.order_no)) == t).all()
    if len(by_no) == 1:
        return by_no[0], None
    if len(by_no) > 1:
        return None, (f"Sale Order No '{typed}' matches {len(by_no)} orders "
                      f"({', '.join(o.erp_no for o in by_no)}) — use the ERP No")
    return None, f"Sale Order '{typed}' is not in this project"


def _find_claim_bill(project_code, typed):
    """Approved claim bill by ERP No (CLM001), else by its Bill No if unique."""
    t = _s(typed).upper()
    base = BillingMaster.query.filter(BillingMaster.project_code == project_code,
                                      BillingMaster.mode == CLAIM)
    b = base.filter(func.upper(func.trim(BillingMaster.erp_no)) == t).first()
    if not b:
        hits = base.filter(func.upper(func.trim(BillingMaster.billing_no)) == t).all()
        approved = [h for h in hits if h.workflow_status == "Approved"]
        if len(approved) > 1:
            return None, (f"Claim Bill No '{typed}' matches {len(approved)} approved claim bills "
                          f"({', '.join(h.erp_no for h in approved)}) — use the ERP No")
        b = (approved or hits or [None])[0]
    if not b:
        return None, f"Claim Bill '{typed}' is not in this project"
    if b.workflow_status != "Approved":
        return None, f"Claim Bill {b.erp_no} is {b.workflow_status} — it must be Approved before certifying"
    return b, None


def _lines_from_lookup(data):
    """The form's grid rows from get_order_lookup's data (BOQ first, like the form)."""
    out = []
    for typ, src in (("boq", data.get("boqItems") or []), ("non-boq", data.get("items") or [])):
        for i, it in enumerate(src, start=1):
            out.append({
                "type":              typ,
                "slNo":              it.get("slNo") or i,
                "ogSaleOrderItemId": it.get("ogSaleOrderItemId") or it.get("id"),
                "itemCode":          it.get("itemCode") or "",
                "itemDisplayCode":   it.get("itemDisplayCode") or "",
                "itemName":          (it.get("itemName") or "").strip(),
                "unit":              it.get("unit") or "",
                "orderQty":          it.get("orderQty") or 0,
                "claimQty":          it.get("claimQty") or 0,   # certified: the claim bill's qty
                "rate":              it.get("rate") or 0,
                "gstPercent":        it.get("gstPercent") or 0,
            })
    return out


def _load_parent(project_code, mode, typed, cache):
    """→ (parent dict | None, error | None). Cached per upload."""
    k = _s(typed).upper()
    if k in cache:
        return cache[k]
    from app.modules.project_mgmt.custom_billing.billing.service import get_order_lookup
    if mode == CLAIM:
        so, err = _find_sale_order(project_code, typed)
        if err:
            out = (None, err)
        elif so.workflow_status != "Approved":
            out = (None, f"Sale Order {so.erp_no} is {so.workflow_status} — only Approved orders can be billed")
        else:
            body, code = get_order_lookup({"projectCode": project_code, "mode": CLAIM, "ogSaleOrderNo": so.erp_no})
            out = ((None, body.get("message")) if code != 200 else
                   ({"id": so.id, "ref": so.erp_no, "title": so.order_title,
                     "lines": _lines_from_lookup(body["data"])}, None))
    else:
        cb, err = _find_claim_bill(project_code, typed)
        if err:
            out = (None, err)
        else:
            body, code = get_order_lookup({"projectCode": project_code, "mode": CERT, "claimBillId": cb.id})
            if code != 200:
                out = (None, body.get("message"))
            else:
                active = BillingMaster.query.filter(
                    BillingMaster.claim_bill_id == cb.id, BillingMaster.mode == CERT,
                    BillingMaster.workflow_status != "Rejected").all()
                out = ({"id": cb.id, "ref": cb.erp_no, "billNo": cb.billing_no,
                        "claim": cb, "saleOrderNo": cb.og_sale_order_erp_no, "jobLocation": cb.job_location,
                        "note": cb.note, "existing": [a.erp_no for a in active],
                        "lines": _lines_from_lookup(body["data"])}, None)
    cache[k] = out
    return out


def _use_locations(project_code):
    return {
        _key(l.location_name): l.location_name
        for l in ProjectLocation.query.filter_by(project_code=project_code, location_type="Use").all()
        if l.location_name
    }


# ── validation ───────────────────────────────────────────────────

_HEADER = {
    CLAIM: (("billDate", "Bill Date"), ("saleOrderNo", "Sale Order No"),
            ("jobLocation", "Job Location"), ("note", "Note")),
    CERT:  (("billDate", "Bill Date"), ("jobLocation", "Job Location"), ("note", "Note")),
}


def _validate(rows_raw, project, mode):
    cfg = _CFG[mode]
    gcol, qcol = cfg["group"], cfg["qty"]
    locations = _use_locations(project.project_code)
    cache = {}
    from app.modules.project_mgmt.custom_billing.billing.service import certified_before_claim

    # rows grouped by the group column, file order kept
    groups, orphans = {}, []
    for raw in rows_raw:
        g = _ref(raw.get(gcol))
        if not g:
            orphans.append({**_row_out(raw, mode), "errors": [f"{cfg['groupLabel']} is required"],
                            "errorFields": [gcol]})
            continue
        groups.setdefault(g.upper(), []).append(raw)

    existing_bill_nos = set()
    if mode == CLAIM and groups:
        existing_bill_nos = {
            (n or "").strip().upper() for (n,) in db.session.query(BillingMaster.billing_no).filter(
                BillingMaster.project_code == project.project_code, BillingMaster.mode == CLAIM,
                func.upper(func.trim(BillingMaster.billing_no)).in_(list(groups)))
        }

    docs = []
    for gkey, raws in groups.items():
        d = {
            "ref":       _ref(raws[0].get(gcol)),
            "rowNos":    [r.get("rowNo") for r in raws],
            "errors":    [],
            "warnings":  [],
            "errorFields": [],
        }

        def bad(field, msg, d=d):
            d["errors"].append(msg)
            if field and field not in d["errorFields"]:
                d["errorFields"].append(field)

        # header values: first non-blank wins, a different value later is an error
        for col, label in _HEADER[mode]:
            val, first_row = "", None
            for r in raws:
                v = _s(r.get(col))
                if not v:
                    continue
                if not val:
                    val, first_row = v, r.get("rowNo")
                elif (_key(v) != _key(val) if col != "billDate" else parse_date(v) != parse_date(val)):
                    bad(col, f"{label} differs between row {first_row} ('{val}') and row {r.get('rowNo')} ('{v}')")
                    break
            d[col] = val

        if not d["billDate"]:
            bad("billDate", "Bill Date is required")
        else:
            bd = parse_date(d["billDate"])
            if not bd:
                bad("billDate", f"Bill Date '{d['billDate']}' is not a valid date (use DD-MM-YYYY)")
            else:
                d["billDate"] = fmt_date(bd)

        if mode == CLAIM:
            d["billNo"] = d["ref"]
            if len(d["billNo"]) > 50:
                bad("billNo", "Bill No is longer than 50 characters")
            if gkey in existing_bill_nos:
                d["warnings"].append(f"Bill No '{d['billNo']}' already exists on a claim bill in this project")
            if not d["saleOrderNo"]:
                bad("saleOrderNo", "Sale Order No is required")
                parent = None
            else:
                parent, err = _load_parent(project.project_code, mode, d["saleOrderNo"], cache)
                if err:
                    bad("saleOrderNo", err)
        else:
            parent, err = _load_parent(project.project_code, mode, d["ref"], cache)
            if err:
                bad("claimBill", err)
            elif parent["existing"]:
                d["warnings"].append(f"Claim Bill {parent['ref']} already has certified bill(s) "
                                     f"{', '.join(parent['existing'])}")

        if d["jobLocation"]:
            canon = locations.get(_key(d["jobLocation"]))
            if canon:
                d["jobLocation"] = canon
            elif not locations:
                bad("jobLocation", "This project has no Use locations set up (Settings › Project Location)")
            else:
                bad("jobLocation", f"Job Location '{d['jobLocation']}' is not a Use location of this project")
        elif mode == CLAIM:
            bad("jobLocation", "Job Location is required")
        elif parent:
            d["jobLocation"] = parent.get("jobLocation") or ""

        if parent:
            d["parentId"] = parent["id"]
            d["parentRef"] = parent["ref"]
            if mode == CLAIM:
                d["saleOrderNo"] = parent["ref"]
                d["orderTitle"] = parent.get("title")
            else:
                d["claimBillNo"] = parent.get("billNo")
                late = certified_before_claim(parse_date(d["billDate"]), parent["claim"])
                if late:
                    d["warnings"].append(late)
                d["saleOrderNo"] = parent.get("saleOrderNo")
                if not d["note"]:
                    d["note"] = parent.get("note") or ""

        # item rows → parent lines
        items, taken = [], {}
        lines = parent["lines"] if parent else []
        for raw in raws:
            it = _row_out(raw, mode)

            def ibad(field, msg, it=it):
                it["errors"].append(msg)
                it["errorFields"].append(field)

            if parent:
                idx, err, field = match_line(raw, lines, cfg["parent"].lower())
                if err:
                    ibad(field, err)
                elif idx in taken:
                    ibad("itemCode", f"Same line as row {taken[idx]} (SL {lines[idx]['slNo']})")
                else:
                    taken[idx] = raw.get("rowNo")
                    ln = lines[idx]
                    it["_line"] = idx
                    it.update({"slNo": ln["slNo"], "itemType": "BOQ" if ln["type"] == "boq" else "Non-BOQ",
                               "itemCode": ln["itemDisplayCode"] or ln["itemCode"], "itemName": ln["itemName"],
                               "unit": ln["unit"], "rate": float(ln["rate"] or 0), "orderQty": float(ln["orderQty"] or 0)})

            qty, err = num(raw.get(qcol), cfg["qtyLabel"], allow_negative=True)
            if err:
                ibad(qcol, err)
            gst, err = num(raw.get("gstPercent"), "GST %", required=False, max_value=100)
            if err:
                ibad("gstPercent", err)

            if "_line" in it and qty is not None and not err:
                ln = lines[it["_line"]]
                gst = gst if gst is not None else Decimal(str(ln["gstPercent"] or 0))
                amount = _q2(qty * Decimal(str(ln["rate"] or 0)))
                it.update({"_qty": qty, "_gst": gst, qcol: float(qty), "gstPercent": float(gst),
                           "amount": float(amount), "gstAmount": float(_q2(amount * gst / 100)),
                           "_amount": amount, "_gstAmount": _q2(amount * gst / 100)})
                if mode == CLAIM and ln["orderQty"] and beyond(qty, ln["orderQty"]):
                    it["warnings"].append(f"Claim Qty {qty} is more than Order Qty {ln['orderQty']}")
                if mode == CERT and beyond(qty, ln["claimQty"]):
                    it["warnings"].append(f"Certified Qty {qty} is more than Claim Qty {ln['claimQty']}")
            items.append(it)

        bad_items = sum(1 for i in items if i["errors"])
        if bad_items:
            bad(None, f"{bad_items} item row{' needs' if bad_items == 1 else 's need'} correction")

        basic = sum((i.get("_amount", Decimal("0")) for i in items), Decimal("0"))
        gst = sum((i.get("_gstAmount", Decimal("0")) for i in items), Decimal("0"))
        d.update({
            "items":       items,
            "itemCount":   len(items),
            "lineCount":   len(lines),
            "basicAmount": float(_q2(basic)),
            "gstAmount":   float(_q2(gst)),
            "totalAmount": float(_q2(basic + gst)),
            "_lines":      lines,
        })
        d["valid"] = not d["errors"]
        docs.append(d)
    return docs, orphans


def _row_out(raw, mode):
    qcol = _CFG[mode]["qty"]
    return {
        "rowNo":      raw.get("rowNo"),
        "itemType":   _s(raw.get("itemType")),
        "slNo":       _ref(raw.get("slNo")),
        "itemCode":   _s(raw.get("itemCode")),
        "itemName":   _s(raw.get("itemName")),
        qcol:         _s(raw.get(qcol)),
        "gstPercent": _s(raw.get("gstPercent")),
        "amount":     0.0,
        "gstAmount":  0.0,
        "errors":     [],
        "warnings":   [],
        "errorFields": [],
    }


def _public(doc):
    out = {k: v for k, v in doc.items() if not k.startswith("_")}
    out["items"] = [{k: v for k, v in i.items() if not k.startswith("_")} for i in doc["items"]]
    return out


def _summary(docs, orphans):
    valid = [d for d in docs if d["valid"]]
    return {
        "totalBills":   len(docs),
        "validBills":   len(valid),
        "invalidBills": len(docs) - len(valid),
        "totalRows":    sum(d["itemCount"] for d in docs) + len(orphans),
        "orphanRows":   len(orphans),
        "validAmount":  round(sum(d["totalAmount"] for d in valid), 2),
    }


def _precheck(data, user_id, need_rows=True):
    project_code = data.get("projectCode")
    mode = _s(data.get("mode"))
    if not project_code:
        return None, None, None, res("projectCode required", [], 400)
    if mode not in _CFG:
        return None, None, None, res(f"mode must be {CLAIM} or {CERT}", [], 400)
    project = Project.query.filter_by(project_code=project_code).first()
    if not project:
        return None, None, None, res("Project not found", [], 404)
    if not is_creator(project_code, mode, user_id):
        return None, None, None, res(
            f"You are not a {'Sale Claim' if mode == CLAIM else 'Sale Certified'} bill creator for this project",
            [], 403)
    if not need_rows:
        return project, mode, None, None
    rows = data.get("rows") or []
    if not isinstance(rows, list):
        return None, None, None, res("rows must be a list", [], 400)
    if not rows:
        return None, None, None, res("No rows found in the file", [], 400)
    if len(rows) > MAX_ROWS:
        return None, None, None, res(f"Too many rows ({len(rows)}). Max {MAX_ROWS} per upload — split the file.",
                                     [], 400)
    return project, mode, rows, None


# ══════════════════════════════════════════════════════════════════
# PUBLIC
# ══════════════════════════════════════════════════════════════════

def get_bulk_billing_reference(data, user_id):
    """Pick lists for the template's Reference sheet."""
    try:
        project, mode, _, err = _precheck(data, user_id, need_rows=False)
        if err:
            return err
        locations = sorted(_use_locations(project.project_code).values(), key=str.lower)
        out = {"jobLocations": locations}
        if mode == CLAIM:
            out["saleOrders"] = [
                {"erpNo": o.erp_no, "orderNo": o.order_no, "title": o.order_title,
                 "date": fmt_date(o.og_sale_order_date)}
                for o in OgSaleOrderMaster.query.filter_by(project_code=project.project_code,
                                                           workflow_status="Approved")
                .order_by(OgSaleOrderMaster.id.desc()).all()
            ]
        else:
            out["claimBills"] = [
                {"erpNo": b.erp_no, "billNo": b.billing_no, "saleOrderNo": b.og_sale_order_erp_no,
                 "date": fmt_date(b.billing_date), "jobLocation": b.job_location}
                for b in BillingMaster.query.filter_by(project_code=project.project_code, mode=CLAIM,
                                                       workflow_status="Approved")
                .order_by(BillingMaster.id.desc()).all()
            ]
        return res("Reference data fetched", out, 200)
    except Exception as e:
        return res(str(e), [], 500)


def validate_bulk_billing(data, user_id):
    try:
        project, mode, rows, err = _precheck(data, user_id)
        if err:
            return err
        docs, orphans = _validate(rows, project, mode)
        return res("Validated", {
            "summary":    _summary(docs, orphans),
            "bills":      [_public(d) for d in docs],
            "orphanRows": orphans,
        }, 200)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def _payload_items(doc, mode):
    """Every parent line, typed values on the matched ones, qty 0 on the rest."""
    by_line = {i["_line"]: i for i in doc["items"] if "_line" in i}
    out = {"boq": [], "non-boq": []}
    for idx, ln in enumerate(doc["_lines"]):
        it = by_line.get(idx)
        lst = out[ln["type"]]
        lst.append({
            "slNo":              ln["slNo"] or len(lst) + 1,
            "ogSaleOrderItemId": ln["ogSaleOrderItemId"] or None,
            "orderQty":          float(ln["orderQty"] or 0),
            "claimQty":          float(it["_qty"]) if it else 0,
            "rate":              float(ln["rate"] or 0),
            "gstPercent":        float(it["_gst"]) if it else float(ln["gstPercent"] or 0),
        })
    return out["non-boq"], out["boq"]


def import_bulk_billing(data, user_id):
    try:
        project, mode, rows, err = _precheck(data, user_id)
        if err:
            return err
        docs, orphans = _validate(rows, project, mode)

        from app.modules.project_mgmt.custom_billing.billing.service import create_billing

        created, failed = [], []
        for d in docs:
            if not d["valid"]:
                failed.append(_public(d))
                continue
            items, boq = _payload_items(d, mode)
            form = {
                "projectCode": project.project_code,
                "mode":        mode,
                "billingDate": d["billDate"],
                "note":        d["note"] or "",
                "jobLocation": d["jobLocation"] or "",
                "items":       json.dumps(items),
                "boqItems":    json.dumps(boq),
            }
            if mode == CLAIM:
                form.update({"ogSaleOrderNo": d["saleOrderNo"], "billingNo": d["billNo"]})
            else:
                form["claimBillId"] = str(d["parentId"])
            body, code = create_billing(_FormRequest(form), user_id)
            if code != 201:
                db.session.rollback()
                d["valid"] = False
                d["errors"] = d["errors"] + [f"Could not save: {body.get('message')}"]
                failed.append(_public(d))
                continue
            r = body.get("data") or {}
            created.append({
                "ref":            d["ref"],
                "id":             r.get("id"),
                "erpNo":          r.get("erpNo"),
                "billingNo":      r.get("billingNo"),
                "billDate":       d["billDate"],
                "saleOrderNo":    d.get("saleOrderNo"),
                "amount":         d["totalAmount"],
                "itemCount":      d["itemCount"],
                "workflowStatus": "Draft",
            })

        word = "claim bill" if mode == CLAIM else "certified bill"
        msg = f"{len(created)} {word}{'' if len(created) == 1 else 's'} created as Draft"
        if failed or orphans:
            msg += f", {len(failed)} need correction"
        return res(msg, {
            "created":    created,
            "failed":     failed,
            "orphanRows": orphans,
            "summary": {
                "createdCount":  len(created),
                "failedCount":   len(failed),
                "createdAmount": round(sum(c["amount"] for c in created), 2),
            },
        }, 200)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)

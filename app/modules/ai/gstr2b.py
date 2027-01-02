"""
Match the GSTR-2B file of the GST portal with our purchase bills.

The browser reads the Excel and sends the rows of its B2B sheet; nothing is saved. A bill is found by the
vendor's GSTIN and bill number (without spaces, / and leading zeros), else by GSTIN, date and tax.
Nothing of the file is sent to the AI.
"""
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import func

from app.extensions import db
from app.models.purchaseBill import PurchaseBillGst, PurchaseBillMaster
from app.models.vendor import Vendor
from app.modules.ai.finance_plan import fy_start
from app.modules.ai.finance_reports import GST_TYPES, GSTIN, _iso, _project_names, rupees
from app.modules.ai.sarvam import AiError
from app.modules.finance.invoices.journal_link import DEAD
from app.modules.traceability.access import TraceAccess

PAGES = ("accounting_gst_summary", "purchases")
MAX_LINES = 20000
ROWS_SHOWN = 500
NEAR = 1.0  # rupee: the portal and the ERP round differently
# column: words of its heading (the portal uses two heading rows; they are read together)
COLUMNS = {"gstin": ("gstin of supplier",), "name": ("trade/legal name", "trade name", "legal name"), "no": ("invoice number",),
           "date": ("invoice date",), "basic": ("taxable value",), "IGST": ("integrated tax",), "CGST": ("central tax",),
           "SGST": ("state/ut tax", "state tax"), "itc": ("itc availability",)}
NEEDED = ("gstin", "no", "date", "IGST", "CGST", "SGST")
NOT_ERP, NOT_2B, DIFFERENT = "Not in ERP", "Not in GSTR-2B", "Amount different"
ORDER = (NOT_2B, NOT_ERP, DIFFERENT, "Bill number different", "Not approved yet", "In another project", "Matched")


def _plain(number):
    """INV/007, inv-7 and INV 07 are the same bill number."""
    return re.sub(r"[^A-Z0-9]", "", re.sub(r"(?<!\d)0+(?=\d)", "", str(number or "").upper()))


def _money(value):
    try:
        return float(str(value if value not in (None, "") else 0).replace(",", "").replace("₹", "").strip() or 0)
    except ValueError:
        raise AiError(f"“{str(value)[:30]}” is not an amount. Please upload the GSTR-2B Excel as downloaded from the portal.", 400)


def _date(value):
    if isinstance(value, (int, float)) and 20000 < value < 80000:  # Excel's day number
        return date(1899, 12, 30) + timedelta(days=int(value))
    text = str(value or "").strip()
    for form in ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%d-%b-%Y", "%d-%b-%y"):
        try:
            return datetime.strptime(text[:10] if form == "%Y-%m-%d" else text, form).date()
        except ValueError:
            pass
    return None


def read_sheet(lines):
    """[{gstin, no, day, name, tax, basic, itc}], one per invoice: the portal has a line per tax rate."""
    wrong = AiError("This is not the B2B sheet of a GSTR-2B file. Please upload the Excel as downloaded from the GST portal.", 400)
    if not isinstance(lines, list) or not all(isinstance(r, list) for r in lines):
        raise wrong
    if len(lines) > MAX_LINES:
        raise AiError(f"The file has more than {MAX_LINES} lines", 400)
    start = next((i for i, r in enumerate(lines) if any(isinstance(v, str) and GSTIN.fullmatch(v.strip().upper()) for v in r)), None)
    if start is None:
        raise wrong if not lines else AiError("The B2B sheet has no invoice in it.", 400)
    heads = defaultdict(str)
    for r in lines[:start]:
        for i, v in enumerate(r):
            heads[i] += " " + re.sub(r"\s+", " ", str(v or "")).lower()
    where = {}
    for key, words in COLUMNS.items():
        found = next((i for w in words for i, text in sorted(heads.items()) if w in text), None)
        if found is None and key in NEEDED:
            raise wrong
        where[key] = found
    out = {}
    for r in lines[start:]:
        cell = lambda key: r[where[key]] if where[key] is not None and where[key] < len(r) else None  # noqa: E731, B023
        gstin, no = str(cell("gstin") or "").strip().upper(), str(cell("no") or "").strip()
        if not GSTIN.fullmatch(gstin) or not no:
            continue
        day = _date(cell("date"))
        if day is None:
            raise AiError(f"The date of invoice {no[:30]} could not be read.", 400)
        row = out.setdefault((gstin, _plain(no) or no, fy_start(day)), {
            "gstin": gstin, "no": no, "day": day, "name": str(cell("name") or "").strip()[:200], "basic": 0.0,
            "tax": dict.fromkeys(GST_TYPES, 0.0), "itc": str(cell("itc") or "").strip().lower() != "no"})
        row["basic"] += _money(cell("basic"))
        for t in GST_TYPES:
            row["tax"][t] += _money(cell(t))
    return list(out.values())


def _our_bills():
    """Every live purchase bill with GST, of all projects: a bill of another project must not look missing."""
    B, G = PurchaseBillMaster, PurchaseBillGst
    tax = defaultdict(lambda: dict.fromkeys(GST_TYPES, 0.0))
    for bill_id, kind, amount in (db.session.query(G.purchase_bill_id, G.gst_type, func.sum(G.gst_amount))
                                  .filter(G.is_selected.is_(True), G.gst_type.in_(GST_TYPES)).group_by(G.purchase_bill_id, G.gst_type)):
        tax[bill_id][kind] = float(amount or 0)
    rows = (db.session.query(B.id, B.purchase_bill_no, B.vendor_bill_no, func.coalesce(B.vendor_bill_date, B.processing_date), B.project_code,
                             B.workflow_status, B.basic_amount, Vendor.ledger_name, Vendor.gstin)
            .join(Vendor, Vendor.id == B.vendor_id)
            .filter(B.workflow_status.notin_(DEAD), func.coalesce(B.status, "Active") == "Active",
                    ~func.coalesce(B.mode, "").ilike("%proforma%")))
    return [{"id": i, "erpNo": no, "no": bill_no, "day": day, "code": code, "approved": status == "Approved", "basic": float(basic or 0),
             "name": name, "gstin": (gstin or "").strip().upper(), "tax": tax[i]}
            for i, no, bill_no, day, code, status, basic, name, gstin in rows if any(tax[i].values())]


def _sum(bills):
    return {t: sum(b["tax"][t] for b in bills) for t in GST_TYPES}


def match(lines, user_id):
    mine = TraceAccess(user_id).projects_for_pages(PAGES)
    if mine == []:
        raise AiError("You do not have permission to see purchase GST", 403)
    portal = read_sheet(lines)
    bills = _our_bills()
    by_no, used = defaultdict(list), set()
    for b in bills:
        by_no[b["gstin"], _plain(b["no"])].append(b)

    pairs, left = [], []
    for p in portal:
        found = [b for b in by_no.get((p["gstin"], _plain(p["no"])), []) if b["id"] not in used] if _plain(p["no"]) else []
        same_year = [b for b in found if fy_start(b["day"]) == fy_start(p["day"])]
        found = same_year or found
        used.update(b["id"] for b in found)
        (pairs if found else left).append((p, found))
    loose = defaultdict(list)
    for b in bills:
        if b["id"] not in used:
            loose[b["gstin"], b["day"]].append(b)
    for p, _ in left:
        found = next((b for b in loose[p["gstin"], p["day"]] if b["id"] not in used
                      and all(abs(b["tax"][t] - p["tax"][t]) <= NEAR for t in GST_TYPES)), None)
        if found:
            used.add(found["id"])
        pairs.append((p, [found] if found else []))

    names, rows = _project_names(), []

    def add(result, p, ours):
        tax_2b, tax_erp = p["tax"] if p else None, _sum(ours) if ours else None
        shown, one = ours[0] if ours else None, p or ours[0]
        row = {"result": result, "no": one["no"], "party": shown["name"] if shown else p["name"], "gstin": one["gstin"], "date": _iso(one["day"]),
               "portal": round(sum(tax_2b.values()), 2) if p else None, "erp": round(sum(tax_erp.values()), 2) if ours else None,
               "itc": ("Yes" if p["itc"] else "No") if p else None, "basic": round(one["basic"], 2)}
        row["difference"] = round((row["erp"] or 0) - (row["portal"] or 0), 2)
        if shown:
            row.update(docType="PURCHASE_BILL", docId=shown["id"], erpNo=", ".join(b["erpNo"] for b in ours),
                       project=names.get(shown["code"]) or shown["code"])
        rows.append(row)

    for p, ours in pairs:
        seen = [b for b in ours if mine is None or b["code"] in mine]
        if not ours:
            add(NOT_ERP, p, None)
        elif not seen:
            add("In another project", p, None)  # only that it exists, nothing else of it
        else:
            tax = _sum(ours)
            same = all(abs(tax[t] - p["tax"][t]) <= NEAR for t in GST_TYPES)
            add(DIFFERENT if not same else "Bill number different" if _plain(ours[0]["no"]) != _plain(p["no"])
                else "Matched" if all(b["approved"] for b in ours) else "Not approved yet", p, seen if len(seen) == len(ours) else ours)
    (year, month), _ = Counter((p["day"].year, p["day"].month) for p in portal).most_common(1)[0]
    for b in bills:
        if b["id"] not in used and (b["day"].year, b["day"].month) == (year, month) and (mine is None or b["code"] in mine):
            add(NOT_2B, None, [b])

    return _answer(rows, date(year, month, 1), mine is None)


def _answer(rows, month, every_project):
    groups = defaultdict(list)
    for r in rows:
        groups[r["result"]].append(r)
    rows.sort(key=lambda r: (ORDER.index(r["result"]), -max(r["portal"] or 0, r["erp"] or 0)))
    risk, missing = sum(r["erp"] for r in groups[NOT_2B]), sum(r["portal"] for r in groups[NOT_ERP])
    in_file = [r for r in rows if r["portal"] is not None]
    findings = [f"{len(groups['Matched'])} of {len(in_file)} invoices of the GSTR-2B file match the ERP."]
    for result, text in ((NOT_2B, "are in the ERP but not in GSTR-2B: this input credit is at risk until the vendor files them"),
                         (NOT_ERP, "are in GSTR-2B but not in the ERP: enter them, or check if they are really ours"),
                         (DIFFERENT, "have a different GST amount or type"), ("Bill number different", "look the same, but the bill number is different"),
                         ("Not approved yet", "are in the ERP but not approved yet")):
        if groups[result]:
            findings.append(f"{len(groups[result])} {text} ({rupees(sum(r['erp'] if result == NOT_2B else r['portal'] for r in groups[result]))}).")
    blocked = [r for r in in_file if r["itc"] == "No"]
    if blocked:
        findings.append(f"The portal says input credit is not available on {len(blocked)} invoice(s): {rupees(sum(r['portal'] for r in blocked))}.")
    vendors = defaultdict(float)
    for r in groups[NOT_2B]:
        vendors[r["party"]] += r["erp"]
    if vendors:
        top = sorted(vendors.items(), key=lambda x: -x[1])[:3]
        findings.append("Ask these vendors first: " + ", ".join(f"{n} ({rupees(v)})" for n, v in top) + ".")
    notes = [f"ERP bills dated {month:%B %Y} are checked, the month most invoices of the file are from.",
             "Credit and debit notes of the file are not matched."]
    if groups[NOT_2B] and any(not GSTIN.fullmatch(r["gstin"]) for r in groups[NOT_2B]):
        notes.append("Some of these vendors have no valid GSTIN in the vendor master, so their bills cannot be found in the file.")
    return {"title": "GSTR-2B against purchase bills", "notes": notes, "findings": findings,
            "filters": [["Month", f"{month:%B %Y}"], ["Project", "All projects" if every_project else "All projects you can see"]],
            "cards": [["Matched GST", sum(r["portal"] for r in groups["Matched"])], ["Credit at risk", risk], ["Not in the ERP", missing]],
            "columns": [["result", "Result", "text"], ["no", "Vendor bill", "link"], ["portal", "GST in 2B", "amount"], ["erp", "GST in ERP", "amount"],
                        ["difference", "Difference", "amount"], ["party", "Vendor", "text"], ["gstin", "GSTIN", "text"], ["date", "Bill date", "date"],
                        ["basic", "Basic", "amount"], ["itc", "Credit allowed", "text"], ["erpNo", "ERP number", "text"], ["project", "Project", "text"]],
            "rows": rows[:ROWS_SHOWN], "totalRows": len(rows)}

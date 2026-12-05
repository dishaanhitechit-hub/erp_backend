"""
Bulk GRN import — Excel with two sheets, backfilling Indent + PO.

Same flow as the other bulk uploads: the frontend parses the workbook into
plain rows and posts them here.

  Sheet "GRN":   one row = one GRN
      grnRef, grnDate, receivedCategory, itemCategory, costHead, partyCode,
      erpPoNo, poRef, challanNo, challanDate, partyBillNo, partyBillDate,
      vehicleNo, deliveredConcern, physicallyVerifiedBy, billingAddress,
      shippingAddress
  Sheet "Items": one row = one received line, linked to its GRN by grnRef
      grnRef, itemCode, qty, rate, gstPercent, useLocation, storeLocation, note

How each GRN gets its order
  * ERP PO No filled  → the GRN links to that existing *Approved* PO. Each item
    must be on the PO and the qty must fit the PO line's balance (already
    received + earlier rows in this file). Nothing is backfilled.
  * ERP PO No blank   → an Indent and a PO are backfilled. GRNs sharing the same
    PO Ref share one Indent + one PO (one order line per received line, PO qty
    = received qty). Blank PO Ref = one Indent + PO for that GRN alone.
    A PO Ref group is saved in one transaction: one bad GRN holds the group.

Received category (GRN type)
  * Purchases_Order       → partyCode = vendor ledger code (required)
  * Customer_Supply_Order → no party
  * Site_Transfer_Order   → partyCode = the project the goods came from

Everything is created as Draft. Each document then goes through its own
approval path; submit_order / submit_grn enforce the chain (PO needs its
Indent approved, GRN needs its PO approved). Attachments are not part of bulk.

Permissions: goods_received_note creator + EDIT always; when a GRN needs
backfilling, also indent EDIT and order creator + EDIT — the same rules the
single forms apply.

Endpoints (see routes.py):
  GET  /resource/grn/bulk/reference?projectCode  → lookups for the template
  POST /resource/grn/bulk/validate               → dry run
  POST /resource/grn/bulk/import                 → create as Draft
"""

import re
import uuid as _uuid
from collections import defaultdict
from datetime import datetime, date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from sqlalchemy import func

from app.extensions import db
from app.response import res
from app.models.asset import Asset
from app.models.category_group import CategoryMaster
from app.models.grnMaster import GrnMaster, GrnItem
from app.models.indent_item import IndentItem
from app.models.indent_master import IndentMaster
from app.models.item import Item
from app.models.orderMaster import OrderMaster, OrderItem
from app.models.project import Project
from app.models.vendor import Vendor
from app.modules.work_flow import is_creator

_GRN, _ORDER, _INDENT = "goods_received_note", "order", "indent"
MAX_GRNS = 1000
MAX_ITEMS = 5000
_TWO = Decimal("0.01")

PURCHASE, CUSTOMER_SUPPLY, SITE_TRANSFER = (
    "Purchases_Order", "Customer_Supply_Order", "Site_Transfer_Order")
RECEIVED_CATEGORIES = (PURCHASE, CUSTOMER_SUPPLY, SITE_TRANSFER)

_CATEGORY_ALIASES = {
    "purchasesorder": PURCHASE, "purchaseorder": PURCHASE, "purchases": PURCHASE,
    "purchase": PURCHASE, "po": PURCHASE, "vendor": PURCHASE,
    "customersupplyorder": CUSTOMER_SUPPLY, "customersupply": CUSTOMER_SUPPLY,
    "clientsupply": CUSTOMER_SUPPLY, "cs": CUSTOMER_SUPPLY,
    "sitetransferorder": SITE_TRANSFER, "sitetransfer": SITE_TRANSFER,
    "transfer": SITE_TRANSFER, "st": SITE_TRANSFER,
}

# cost head is a fixed list (same as the GRN / PO forms): it also decides
# whether the lines are normal items (Project_Work) or assets (Fixed_Asset)
PROJECT_WORK, FIXED_ASSET = "Project_Work", "Fixed_Asset"
_COST_HEAD_ALIASES = {
    "projectwork": PROJECT_WORK, "project": PROJECT_WORK, "pw": PROJECT_WORK,
    "fixedasset": FIXED_ASSET, "asset": FIXED_ASSET, "fa": FIXED_ASSET,
}
_COST_HEADS_BY_CATEGORY = {
    PURCHASE: (PROJECT_WORK, FIXED_ASSET),
    CUSTOMER_SUPPLY: (PROJECT_WORK,),
    SITE_TRANSFER: (PROJECT_WORK, FIXED_ASSET),
}

_DATE_FORMATS = (
    "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%Y/%m/%d",
    "%d-%b-%Y", "%d %b %Y", "%d-%B-%Y", "%d %B %Y", "%d-%b-%y", "%d/%m/%y", "%d-%m-%y",
)
_TIME_FORMATS = ("%H:%M:%S", "%H:%M", "%I:%M %p", "%I:%M:%S %p")

# column limits (model sizes)
_LEN = {
    "costHead": 50, "challanNo": 100, "partyBillNo": 100, "vehicleNo": 100,
    "deliveredConcern": 200, "physicallyVerifiedBy": 200,
    "useLocation": 150, "storeLocation": 150,
}


# ── normalisers ──────────────────────────────────────────────────

def _s(v):
    return "" if v is None else str(v).strip()


def _key(v):
    return re.sub(r"[\s_\-./]", "", _s(v).lower())


def _ref(v):
    """Refs / codes as typed: '1', '1.0' (Excel numbers) and ' 1 ' are the same."""
    raw = _s(v)
    if re.fullmatch(r"\d+\.0+", raw):
        raw = raw.split(".")[0]
    return raw


def _parse_date(v):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    raw = _s(v)
    if not raw:
        return None
    raw = raw.split("T")[0].split(" ")[0].strip()
    for fmt in _DATE_FORMATS:
        try:
            d = datetime.strptime(raw, fmt).date()
            if 1900 <= d.year <= 9999:
                return d
        except ValueError:
            continue
    return None


def _parse_datetime(v):
    """Date with an optional time ('05-11-2026 14:30'); date-only → midnight."""
    if isinstance(v, datetime):
        return v
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day)
    raw = _s(v).replace("T", " ")
    if not raw:
        return None
    parts = raw.split(" ", 1)
    d = _parse_date(parts[0])
    if not d:
        return None
    t = parts[1].strip() if len(parts) > 1 else ""
    if not t:
        return datetime(d.year, d.month, d.day)
    t = t.split(".")[0].replace("Z", "")
    for fmt in _TIME_FORMATS:
        try:
            tm = datetime.strptime(t, fmt).time()
            return datetime.combine(d, tm)
        except ValueError:
            continue
    return None


def _num(v, label, *, required=True, positive=False, max_value=None):
    """Returns (Decimal|None, error|None)."""
    raw = _s(v).replace(",", "").replace("₹", "").replace("%", "").strip()
    if raw in ("", "-"):
        return (None, f"{label} is required") if required else (None, None)
    try:
        n = Decimal(raw)
    except InvalidOperation:
        return None, f"{label} '{_s(v)}' is not a valid number"
    if not n.is_finite():
        return None, f"{label} '{_s(v)}' is not a valid number"
    if positive and n <= 0:
        return None, f"{label} must be greater than 0"
    if n < 0:
        return None, f"{label} cannot be negative"
    if max_value is not None and n > max_value:
        return None, f"{label} cannot be more than {max_value}"
    return n, None


def _fmt(d):
    return d.strftime("%Y-%m-%d") if d else None


def _fmt_dt(d):
    if not d:
        return None
    return d.strftime("%Y-%m-%d") if (d.hour, d.minute, d.second) == (0, 0, 0) \
        else d.strftime("%Y-%m-%d %H:%M")


def _q2(d):
    return d.quantize(_TWO, rounding=ROUND_HALF_UP)


def _f3(d):
    return float(round(d, 3))


def _qty_txt(d):
    """75.000 → '75', 12.500 → '12.5' (for messages)."""
    return format(round(d, 3).normalize(), "f")


# ── permissions ──────────────────────────────────────────────────

def _rights(project_code, user_id, is_super):
    """What this user may create in the project, by the single forms' rules."""
    if is_super:
        return {"grn": True, "order": True, "indent": True}
    from app.middleware.project_guard import _user_has_edit
    return {
        "grn":    bool(is_creator(project_code, _GRN, user_id))
                  and _user_has_edit(project_code, user_id, (_GRN,)),
        "order":  bool(is_creator(project_code, _ORDER, user_id))
                  and _user_has_edit(project_code, user_id, (_ORDER,)),
        "indent": _user_has_edit(project_code, user_id, (_INDENT,)),
    }


# ── lookups (one query each, only the codes used in the file) ────

class _Ctx:
    def __init__(self, project, grns_raw, items_raw):
        self.project = project
        self.today = date.today()

        codes = {_ref(i.get("itemCode")).upper() for i in items_raw if _ref(i.get("itemCode"))}
        self.items = {}
        self.assets = {}
        if codes:
            for it in Item.query.filter(func.upper(Item.item_code).in_(codes)).all():
                self.items[it.item_code.upper()] = it
            for a in Asset.query.filter(func.upper(Asset.asset_code).in_(codes)).all():
                self.assets[a.asset_code.upper()] = a

        self.categories = {}
        for c in CategoryMaster.query.all():
            self.categories[(c.fixed_code or "").upper()] = c
            self.categories.setdefault((c.category_name or "").strip().upper(), c)

        party = {_ref(g.get("partyCode")).upper() for g in grns_raw if _ref(g.get("partyCode"))}
        self.vendors, self.projects = {}, {}
        if party:
            for v in Vendor.query.filter(func.upper(Vendor.ledger_code).in_(party)).all():
                self.vendors[v.ledger_code.upper()] = v
            for p in Project.query.filter(func.upper(Project.project_code).in_(party)).all():
                self.projects[p.project_code.upper()] = p

        po_nos = {_ref(g.get("erpPoNo")).upper() for g in grns_raw if _ref(g.get("erpPoNo"))}
        self.orders = {}
        self.pre_received = {}
        if po_nos:
            for o in OrderMaster.query.filter(func.upper(OrderMaster.order_no).in_(po_nos)).all():
                self.orders[o.order_no.upper()] = o
            from app.modules.resources.grn.service import _pre_received_qty_bulk
            oi_ids = [oi.id for o in self.orders.values() for oi in o.items]
            self.pre_received = _pre_received_qty_bulk(oi_ids)
        # qty already claimed by earlier rows of this file, per order item
        self.claimed = defaultdict(Decimal)

        # possible duplicates of GRNs already in ERP (same party + challan / bill no)
        self.existing_docs = defaultdict(list)
        challans = {_s(g.get("challanNo")).upper() for g in grns_raw if _s(g.get("challanNo"))}
        bills = {_s(g.get("partyBillNo")).upper() for g in grns_raw if _s(g.get("partyBillNo"))}
        if challans or bills:
            q = db.session.query(GrnMaster.grn_no, GrnMaster.vendor_id, GrnMaster.challan_no,
                                 GrnMaster.party_bill_no).filter(
                GrnMaster.project_code == project.project_code,
                GrnMaster.workflow_status.notin_(("Rejected", "Cancelled")),
            )
            for grn_no, vid, ch, pb in q.all():
                if ch and ch.strip().upper() in challans:
                    self.existing_docs[("challan", vid, ch.strip().upper())].append(grn_no)
                if pb and pb.strip().upper() in bills:
                    self.existing_docs[("bill", vid, pb.strip().upper())].append(grn_no)

    def category(self, v):
        return self.categories.get(_s(v).upper())


# ── validation ───────────────────────────────────────────────────

def _validate_item(raw, ctx):
    r = {
        "rowNo":         raw.get("rowNo"),
        "grnRef":        _ref(raw.get("grnRef")),
        "itemCode":      _ref(raw.get("itemCode")),
        "itemName":      None,
        "unit":          None,
        "isAsset":       False,
        "qty":           _s(raw.get("qty")),
        "rate":          _s(raw.get("rate")),
        "gstPercent":    _s(raw.get("gstPercent")),
        "useLocation":   _s(raw.get("useLocation")),
        "storeLocation": _s(raw.get("storeLocation")),
        "note":          _s(raw.get("note")),
        "amount":        0.0,
        "gstAmount":     0.0,
        "errors":        [],
        "warnings":      [],
        "errorFields":   [],
    }

    def bad(field, msg):
        r["errors"].append(msg)
        r["errorFields"].append(field)

    code = r["itemCode"].upper()
    if not code:
        bad("itemCode", "Item Code is required")
    else:
        it, asset = ctx.items.get(code), ctx.assets.get(code)
        if it:
            r["_item"] = it
            r["itemCode"], r["itemName"] = it.item_code, it.item_name
            r["unit"] = it.unit.unit_name if getattr(it, "unit", None) else None
            r["_category"] = it.category_code
        elif asset:
            r["_asset"] = asset
            r["isAsset"] = True
            r["itemCode"], r["itemName"] = asset.asset_code, asset.asset_name
            r["unit"] = asset.unit.unit_name if getattr(asset, "unit", None) else None
            r["_category"] = asset.category_code
        else:
            bad("itemCode", f"Item Code '{r['itemCode']}' is not in the Item or Asset master")

    qty, e = _num(raw.get("qty"), "Qty", positive=True)
    if e:
        bad("qty", e)
    rate, e = _num(raw.get("rate"), "Rate", required=False)
    if e:
        bad("rate", e)
    gst, e = _num(raw.get("gstPercent"), "GST %", required=False, max_value=100)
    if e:
        bad("gstPercent", e)
    r["_qty"], r["_rate"], r["_gst"] = qty, rate, gst

    if not r["storeLocation"]:
        bad("storeLocation", "Store Location is required")
    for f in ("useLocation", "storeLocation"):
        if len(r[f]) > _LEN[f]:
            bad(f, f"{f[0].upper() + f[1:]} is longer than {_LEN[f]} characters")
    return r


def _validate_header(raw, ctx, ref_rows, rights):
    ref = _ref(raw.get("grnRef"))
    g = {
        "rowNo":                raw.get("rowNo"),
        "grnRef":               ref,
        "grnDate":              _s(raw.get("grnDate")),
        "receivedCategory":     _s(raw.get("receivedCategory")),
        "itemCategory":         _s(raw.get("itemCategory")),
        "itemCategoryName":     None,
        "costHead":             _s(raw.get("costHead")),
        "partyCode":            _ref(raw.get("partyCode")),
        "partyName":            None,
        "erpPoNo":              _ref(raw.get("erpPoNo")),
        "poRef":                _ref(raw.get("poRef")),
        "challanNo":            _s(raw.get("challanNo")),
        "challanDate":          _s(raw.get("challanDate")),
        "partyBillNo":          _s(raw.get("partyBillNo")),
        "partyBillDate":        _s(raw.get("partyBillDate")),
        "vehicleNo":            _s(raw.get("vehicleNo")),
        "deliveredConcern":     _s(raw.get("deliveredConcern")),
        "physicallyVerifiedBy": _s(raw.get("physicallyVerifiedBy")),
        "billingAddress":       _s(raw.get("billingAddress")),
        "shippingAddress":      _s(raw.get("shippingAddress")),
        "mode":                 None,      # "LINK" (existing PO) | "BACKFILL"
        "errors":               [],
        "warnings":             [],
        "errorFields":          [],
    }

    def bad(field, msg):
        g["errors"].append(msg)
        if field:
            g["errorFields"].append(field)

    if not ref:
        bad("grnRef", "GRN Ref is required")
    elif len(ref_rows.get(ref.upper(), [])) > 1:
        rows = ", ".join(str(n) for n in ref_rows[ref.upper()])
        bad("grnRef", f"GRN Ref '{ref}' is used on more than one GRN (rows {rows})")

    d = _parse_date(raw.get("grnDate"))
    if not g["grnDate"]:
        bad("grnDate", "GRN Date is required")
    elif not d:
        bad("grnDate", f"GRN Date '{g['grnDate']}' is not a valid date (use DD-MM-YYYY)")
    elif d > ctx.today:
        bad("grnDate", "GRN Date cannot be in the future")
    else:
        g["grnDate"], g["_date"] = _fmt(d), d

    cat = _CATEGORY_ALIASES.get(_key(g["receivedCategory"]))
    if not g["receivedCategory"]:
        bad("receivedCategory", "Received Category is required (Purchases / Customer Supply / Site Transfer)")
    elif not cat:
        bad("receivedCategory",
            f"Received Category '{g['receivedCategory']}' must be Purchases, Customer Supply or Site Transfer")
    else:
        g["receivedCategory"] = cat

    ic = ctx.category(g["itemCategory"])
    if not g["itemCategory"]:
        bad("itemCategory", "Item Category is required")
    elif not ic:
        bad("itemCategory", f"Item Category '{g['itemCategory']}' is not in the category master")
    else:
        g["itemCategory"], g["itemCategoryName"] = ic.fixed_code, ic.category_name

    # party
    pc = g["partyCode"].upper()
    if cat == PURCHASE:
        if not pc:
            bad("partyCode", "Party Code (vendor ledger code) is required for Purchases")
        else:
            v = ctx.vendors.get(pc)
            if not v:
                bad("partyCode", f"Vendor '{g['partyCode']}' is not in the vendor master")
            else:
                g["partyCode"], g["partyName"], g["_vendor"] = v.ledger_code, v.ledger_name, v
                if (v.status or "Active") != "Active":
                    g["warnings"].append(f"Vendor {v.ledger_code} is marked {v.status}")
    elif cat == SITE_TRANSFER:
        if not pc:
            bad("partyCode", "Party Code (from-project code) is required for Site Transfer")
        else:
            p = ctx.projects.get(pc)
            if not p:
                bad("partyCode", f"Project '{g['partyCode']}' is not in the project master")
            elif p.project_code == ctx.project.project_code:
                bad("partyCode", "Site Transfer cannot be from the same project")
            else:
                g["partyCode"], g["partyName"], g["_fromProject"] = (
                    p.project_code, p.client_name or p.project_code, p)
    elif cat == CUSTOMER_SUPPLY:
        if pc:
            g["warnings"].append("Party Code is ignored for Customer Supply")
        g["partyCode"], g["partyName"] = "", ctx.project.client_name

    # dates on the challan / bill
    if g["challanDate"]:
        cd = _parse_datetime(raw.get("challanDate"))
        if not cd:
            bad("challanDate", f"Challan Date '{g['challanDate']}' is not a valid date")
        else:
            g["challanDate"], g["_challanDate"] = _fmt_dt(cd), cd
    if g["partyBillDate"]:
        bd = _parse_date(raw.get("partyBillDate"))
        if not bd:
            bad("partyBillDate", f"Party Bill Date '{g['partyBillDate']}' is not a valid date")
        else:
            g["partyBillDate"], g["_billDate"] = _fmt(bd), bd

    for f, n in _LEN.items():
        if f in g and isinstance(g[f], str) and len(g[f]) > n:
            bad(f, f"{f[0].upper() + f[1:]} is longer than {n} characters")

    # possible duplicate of a GRN already in ERP
    vid = getattr(g.get("_vendor"), "id", None)
    for kind, field, label in (("challan", "challanNo", "Challan No"), ("bill", "partyBillNo", "Party Bill No")):
        if g[field]:
            hit = ctx.existing_docs.get((kind, vid, g[field].upper()))
            if hit:
                g["warnings"].append(f"{label} '{g[field]}' is already on GRN {', '.join(hit)}")

    # how the order is found
    if g["erpPoNo"]:
        g["mode"] = "LINK"
        if g["poRef"]:
            g["warnings"].append("PO Ref is ignored because ERP PO No is filled")
            g["poRef"] = ""
        o = ctx.orders.get(g["erpPoNo"].upper())
        if not o:
            bad("erpPoNo", f"PO '{g['erpPoNo']}' does not exist in ERP")
        else:
            g["_order"] = o
            g["erpPoNo"] = o.order_no
            if o.project_code != ctx.project.project_code:
                bad("erpPoNo", f"PO {o.order_no} belongs to project {o.project_code}")
            elif o.workflow_status != "Approved" or (o.status or "Active") != "Active":
                bad("erpPoNo", f"PO {o.order_no} is {o.workflow_status} — only Approved POs can take a GRN")
            if cat and o.category_code != cat:
                bad("receivedCategory", f"PO {o.order_no} is a {o.category_code}, not {cat}")
            if ic and o.sub_code != ic.fixed_code:
                bad("itemCategory", f"PO {o.order_no} is for item category {o.sub_code}")
            if cat == PURCHASE and g.get("_vendor") and o.vendor_id != g["_vendor"].id:
                bad("partyCode", f"PO {o.order_no} is not for vendor {g['partyCode']}")
            if cat == SITE_TRANSFER and g.get("_fromProject") \
                    and o.transfer_project_site != g["_fromProject"].project_code:
                bad("partyCode", f"PO {o.order_no} is not a transfer from {g['partyCode']}")
            if "_date" in g and o.order_date and g["_date"] < o.order_date:
                bad("grnDate", f"GRN Date is before the PO date ({_fmt(o.order_date)})")
    else:
        g["mode"] = "BACKFILL"
        if not rights["indent"]:
            bad(None, "You do not have Indent edit permission in this project (needed to backfill the Indent)")
        if not rights["order"]:
            bad(None, "You are not a PO creator in this project (needed to backfill the PO)")
    return g


def _check_link_items(g, items, ctx):
    """Map each line to a PO line with balance; claims qty so later rows see less."""
    o = g.get("_order")
    if not o:
        return
    lines = defaultdict(list)
    for oi in o.items:
        lines[((oi.asset_code if oi.is_asset else oi.item_code) or "").upper(), oi.is_asset].append(oi)
    for it in items:
        if it["errors"] or it["_qty"] is None:
            continue
        cands = lines.get((it["itemCode"].upper(), it["isAsset"]), [])
        if not cands:
            it["errors"].append(f"{it['itemCode']} is not on PO {o.order_no}")
            it["errorFields"].append("itemCode")
            continue
        total_left = Decimal("0")
        picked = None
        for oi in cands:
            left = (Decimal(str(oi.qty or 0)) - ctx.pre_received.get(oi.id, Decimal("0"))
                    - ctx.claimed[oi.id])
            total_left += max(left, Decimal("0"))
            if picked is None and left >= it["_qty"]:
                picked = oi
        if not picked:
            it["errors"].append(
                f"Only {_qty_txt(total_left)} of {it['itemCode']} left to receive on PO {o.order_no}")
            it["errorFields"].append("qty")
            continue
        ctx.claimed[picked.id] += it["_qty"]
        it["_orderItem"] = picked
        it["orderQty"] = _f3(Decimal(str(picked.qty or 0)))
        it["preReceivedQty"] = _f3(ctx.pre_received.get(picked.id, Decimal("0")))
        if it["_rate"] is not None and Decimal(str(picked.rate or 0)) != it["_rate"]:
            it["warnings"].append(f"Rate is taken from the PO ({float(picked.rate or 0)}), not the file")
        rate = Decimal(str(picked.rate or 0))
        gst = Decimal(str(picked.gst_percent or 0))
        it["amount"] = float(_q2(it["_qty"] * rate))
        it["gstAmount"] = float(_q2(it["_qty"] * rate * gst / 100))


def _check_backfill_items(g, items):
    for it in items:
        if it["errors"]:
            continue
        if it["_rate"] is None:
            it["errors"].append("Rate is required when the PO is backfilled")
            it["errorFields"].append("rate")
            continue
        if g.get("itemCategory") and it.get("_category") != g["itemCategory"]:
            it["errors"].append(
                f"{it['itemCode']} belongs to category {it.get('_category')}, not {g['itemCategory']}")
            it["errorFields"].append("itemCode")
            continue
        gst = it["_gst"] or Decimal("0")
        amount = it["_qty"] * it["_rate"]
        it["_amount"], it["_gstAmount"] = amount, amount * gst / 100
        it["amount"], it["gstAmount"] = float(_q2(amount)), float(_q2(it["_gstAmount"]))


def _check_cost_head(g, items):
    """Project_Work = normal items, Fixed_Asset = assets. Blank → taken from the
    linked PO, or from the items when backfilling."""
    typed = g["costHead"]
    if typed:
        ch = _COST_HEAD_ALIASES.get(_key(typed))
        if not ch:
            g["errors"].append(f"Cost Head '{typed}' must be Project Work or Fixed Asset")
            g["errorFields"].append("costHead")
            return
    else:
        o = g.get("_order")
        if g["mode"] == "LINK" and o and o.cost_head in (PROJECT_WORK, FIXED_ASSET):
            ch = o.cost_head
        elif g["mode"] == "LINK":
            ch = PROJECT_WORK
        else:
            good = [i for i in items if not i["errors"]]
            ch = FIXED_ASSET if good and all(i["isAsset"] for i in good) else PROJECT_WORK
    g["costHead"] = ch

    allowed = _COST_HEADS_BY_CATEGORY.get(g["receivedCategory"])
    if allowed and ch not in allowed:
        g["errors"].append(f"Cost Head {ch.replace('_', ' ')} is not allowed for "
                           f"{g['receivedCategory'].replace('_', ' ')}")
        g["errorFields"].append("costHead")
        return
    o = g.get("_order")
    if g["mode"] == "LINK" and o and o.cost_head in (PROJECT_WORK, FIXED_ASSET) and o.cost_head != ch:
        g["errors"].append(f"PO {o.order_no} is for cost head {o.cost_head.replace('_', ' ')}")
        g["errorFields"].append("costHead")
        return
    for it in items:
        if it["errors"] or not it["itemCode"]:
            continue
        if ch == FIXED_ASSET and not it["isAsset"]:
            it["errors"].append(f"{it['itemCode']} is not an asset — Fixed Asset GRNs take asset codes only")
            it["errorFields"].append("itemCode")
        elif ch == PROJECT_WORK and it["isAsset"]:
            it["errors"].append(f"{it['itemCode']} is an asset — use Cost Head Fixed Asset for assets")
            it["errorFields"].append("itemCode")


def _validate(grns_raw, items_raw, project, rights):
    ctx = _Ctx(project, grns_raw, items_raw)

    items_by_ref = {}
    for raw in items_raw:
        it = _validate_item(raw, ctx)
        items_by_ref.setdefault(it["grnRef"].upper(), []).append(it)

    ref_rows = {}
    for g in grns_raw:
        ref_rows.setdefault(_ref(g.get("grnRef")).upper(), []).append(g.get("rowNo"))

    grns, seen = [], set()
    for raw in grns_raw:
        g = _validate_header(raw, ctx, ref_rows, rights)
        ref_u = g["grnRef"].upper()
        items = [] if ref_u in seen else items_by_ref.get(ref_u, [])
        if ref_u:
            seen.add(ref_u)
        if not items and g["grnRef"] and len(ref_rows.get(ref_u, [])) == 1:
            g["errors"].append(f"No items found for GRN Ref '{g['grnRef']}' on the Items sheet")
        _check_cost_head(g, items)
        if g["mode"] == "LINK":
            _check_link_items(g, items, ctx)
        else:
            _check_backfill_items(g, items)
        g["items"] = items
        grns.append(g)

    # PO Ref groups (backfill only): one Indent + PO for the group
    groups = defaultdict(list)
    for g in grns:
        if g["mode"] == "BACKFILL":
            key = ("REF", g["poRef"].upper()) if g["poRef"] else ("GRN", g["grnRef"].upper(), g["rowNo"])
            groups[key].append(g)
    for key, members in groups.items():
        if key[0] != "REF" or len(members) < 2:
            continue
        first = members[0]
        for g in members[1:]:
            for f, label in (("receivedCategory", "Received Category"), ("itemCategory", "Item Category"),
                             ("partyCode", "Party Code"), ("costHead", "Cost Head")):
                if (g[f] or "").upper() != (first[f] or "").upper():
                    g["errors"].append(
                        f"PO Ref '{g['poRef']}': {label} must match GRN Ref {first['grnRef']} "
                        f"('{first[f] or '-'}') to share one PO")
                    g["errorFields"].append(f)

    # roll item problems up, then hold whole groups that contain a bad GRN
    for g in grns:
        bad_items = sum(1 for i in g["items"] if i["errors"])
        if bad_items:
            g["errors"].append(f"{bad_items} item row{' needs' if bad_items == 1 else 's need'} correction")
    for key, members in groups.items():
        if key[0] == "REF" and len(members) > 1 and any(m["errors"] for m in members):
            bad_refs = [m["grnRef"] for m in members if m["errors"]]
            for m in members:
                if not m["errors"]:
                    m["errors"].append(
                        f"PO Ref '{m['poRef']}' is held: GRN {', '.join(bad_refs)} in the same PO needs correction")

    for g in grns:
        items = g["items"]
        g.update({
            "itemCount":   len(items),
            "basicAmount": round(sum(i["amount"] for i in items), 2),
            "gstAmount":   round(sum(i["gstAmount"] for i in items), 2),
        })
        g["totalAmount"] = round(g["basicAmount"] + g["gstAmount"], 2)
        g["valid"] = not g["errors"]

    orphans = []
    for ref_u, items in items_by_ref.items():
        if ref_u not in seen:
            for it in items:
                it["errors"].insert(0, f"GRN Ref '{it['grnRef']}' is not on the GRN sheet"
                                    if it["grnRef"] else "GRN Ref is required")
                it["errorFields"].append("grnRef")
                orphans.append(it)
    return grns, groups, orphans


def _clean(d):
    return {k: v for k, v in d.items() if not k.startswith("_")}


def _public(g):
    out = _clean(g)
    out["items"] = [_clean(i) for i in g["items"]]
    return out


def _summary(grns, groups, orphans):
    valid = [g for g in grns if g["valid"]]
    po_count = sum(1 for k, m in groups.items() if all(x["valid"] for x in m))
    return {
        "totalGrns":        len(grns),
        "validGrns":        len(valid),
        "invalidGrns":      len(grns) - len(valid),
        "linkedGrns":       sum(1 for g in valid if g["mode"] == "LINK"),
        "backfillGrns":     sum(1 for g in valid if g["mode"] == "BACKFILL"),
        "backfillPos":      po_count,
        "totalItems":       sum(g["itemCount"] for g in grns) + len(orphans),
        "orphanItems":      len(orphans),
        "validAmount":      round(sum(g["totalAmount"] for g in valid), 2),
    }


def _precheck(data, user_id, is_super, need_rows=True):
    project_code = data.get("projectCode")
    if not project_code:
        return None, None, None, None, res("projectCode required", [], 400)
    project = Project.query.filter_by(project_code=project_code).first()
    if not project:
        return None, None, None, None, res("Project not found", [], 404)
    rights = _rights(project_code, user_id, is_super)
    if not rights["grn"]:
        return None, None, None, None, res("You are not a GRN creator for this project", [], 403)
    if not need_rows:
        return project, rights, None, None, None
    grns = data.get("grns") or []
    items = data.get("items") or []
    if not isinstance(grns, list) or not isinstance(items, list):
        return None, None, None, None, res("grns and items must be lists", [], 400)
    if not grns:
        return None, None, None, None, res("No GRNs found on the GRN sheet", [], 400)
    if len(grns) > MAX_GRNS:
        return None, None, None, None, res(
            f"Too many GRNs ({len(grns)}). Max {MAX_GRNS} per upload — split the file.", [], 400)
    if len(items) > MAX_ITEMS:
        return None, None, None, None, res(
            f"Too many item rows ({len(items)}). Max {MAX_ITEMS} per upload — split the file.", [], 400)
    return project, rights, grns, items, None


# ── creation ─────────────────────────────────────────────────────

def _party_fields(g):
    """vendor_id / transfer_project_site as the single PO form sets them."""
    cat = g["receivedCategory"]
    if cat == PURCHASE:
        return g["_vendor"].id, None
    if cat == SITE_TRANSFER:
        return None, g["_fromProject"].project_code
    return None, None


def _unit_of(it):
    return it["unit"]


def _create_backfill(members, project, user_id):
    """One Indent + one PO + every GRN of the group. Caller commits."""
    from app.modules.resources.indent.service import generate_indent_no
    from app.modules.resources.order.service import generate_order_no

    first = members[0]
    start = min(m["_date"] for m in members)
    refs = ", ".join(m["grnRef"] for m in members)
    note = (f"Backfilled by GRN bulk upload (PO Ref {first['poRef']}, GRN Ref {refs})"
            if first["poRef"] else f"Backfilled by GRN bulk upload (GRN Ref {refs})")

    indent = IndentMaster(
        indent_no=generate_indent_no(),
        indent_uuid=str(_uuid.uuid4()),
        project_code=project.project_code,
        category_code=first["itemCategory"],
        indent_date=start,
        remarks=note,
        order_status="Pending",
        workflow_status="Draft",
        current_level=0,
        locked=False,
        created_by=user_id,
    )
    db.session.add(indent)
    db.session.flush()

    vendor_id, transfer = _party_fields(first)
    order = OrderMaster(
        order_no=generate_order_no(),
        order_uuid=str(_uuid.uuid4()),
        project_code=project.project_code,
        category_code=first["receivedCategory"],
        sub_code=first["itemCategory"],
        cost_head=first["costHead"] or None,
        vendor_id=vendor_id,
        transfer_project_site=transfer,
        order_date=start,
        quotation_no="-",
        quotation_date=start,
        billing_address=first["billingAddress"] or project.billing_address,
        shipping_address=first["shippingAddress"] or project.shipping_address,
        order_message=note,
        workflow_status="Draft",
        current_level=0,
        locked=False,
        created_by=user_id,
    )
    db.session.add(order)
    db.session.flush()

    basic = gst_total = Decimal("0")
    for g in members:
        for it in g["items"]:
            ii = IndentItem(
                indent_id=indent.id,
                is_asset=it["isAsset"],
                item_code=None if it["isAsset"] else it["itemCode"],
                asset_code=it["itemCode"] if it["isAsset"] else None,
                qty=it["_qty"],
                location=it["useLocation"] or None,
                note=it["note"] or None,
                created_by=user_id,
            )
            db.session.add(ii)
            db.session.flush()
            gst_pct = it["_gst"] or Decimal("0")
            oi = OrderItem(
                order_id=order.id,
                indent_item_id=ii.id,
                is_asset=it["isAsset"],
                item_code=ii.item_code,
                asset_code=ii.asset_code,
                custom_note=it["note"] or None,
                qty=it["_qty"],
                balance_qty=0,
                location=it["useLocation"] or None,
                rate=it["_rate"],
                amount=it["_amount"],
                gst_percent=gst_pct,
                gst_amount=it["_gstAmount"],
            )
            db.session.add(oi)
            db.session.flush()
            it["_orderItem"] = oi
            basic += it["_amount"]
            gst_total += it["_gstAmount"]
    order.basic_amount = basic
    order.gst_amount = gst_total
    order.total_amount = basic + gst_total

    grns = [_create_grn(g, order, project, user_id) for g in members]
    return indent, order, grns


def _create_grn(g, order, project, user_id):
    from app.modules.resources.grn.service import generate_grn_no, generate_grnl_no
    vendor_id, _ = _party_fields(g)
    grn = GrnMaster(
        grn_no=generate_grn_no(),
        grn_uuid=str(_uuid.uuid4()),
        grn_date=g["_date"],
        project_code=project.project_code,
        received_category=g["receivedCategory"],
        item_category=g["itemCategory"],
        cost_head=g["costHead"] or order.cost_head,
        order_id=order.id,
        vendor_id=vendor_id if vendor_id is not None else order.vendor_id,
        billing_address=g["billingAddress"] or order.billing_address,
        shipping_address=g["shippingAddress"] or order.shipping_address,
        challan_no=g["challanNo"] or None,
        challan_date=g.get("_challanDate"),
        party_bill_no=g["partyBillNo"] or None,
        party_bill_date=g.get("_billDate"),
        deliver_vehicle_no=g["vehicleNo"] or None,
        delivered_concern=g["deliveredConcern"] or None,
        physically_verified_by=g["physicallyVerifiedBy"] or None,
        workflow_status="Draft",
        current_level=0,
        locked=False,
        created_by=user_id,
    )
    db.session.add(grn)
    db.session.flush()
    for line_no, it in enumerate(g["items"], start=1):
        oi = it["_orderItem"]
        db.session.add(GrnItem(
            grn_id=grn.id,
            order_item_id=oi.id,
            is_asset=oi.is_asset,
            item_code=oi.item_code,
            asset_code=oi.asset_code,
            unit=_unit_of(it),
            grnl=generate_grnl_no(line_no),
            note=it["note"] or None,
            current_received_qty=it["_qty"],
            use_location=it["useLocation"] or None,
            store_location=it["storeLocation"] or None,
        ))
    db.session.flush()
    return grn


def _recheck_link_balance(g):
    """Balance can change between validate and import — re-read it in the txn."""
    from app.modules.resources.grn.service import _pre_received_qty_bulk
    need = defaultdict(Decimal)
    for it in g["items"]:
        need[it["_orderItem"].id] += it["_qty"]
    pre = _pre_received_qty_bulk(list(need))
    for it in g["items"]:
        oi = it["_orderItem"]
        left = Decimal(str(oi.qty or 0)) - pre.get(oi.id, Decimal("0"))
        if need[oi.id] > left:
            return f"Only {_qty_txt(left)} of {it['itemCode']} left to receive on PO {g['erpPoNo']} now"
    return None


def _row(g, grn, order, indent):
    return {
        "grnRef":         g["grnRef"],
        "grnId":          grn.id,
        "grnNo":          grn.grn_no,
        "uuid":           grn.grn_uuid,
        "grnDate":        g["grnDate"],
        "partyName":      g["partyName"],
        "orderId":        order.id,
        "orderNo":        order.order_no,
        "indentId":       indent.id if indent else None,
        "indentNo":       indent.indent_no if indent else None,
        "backfilled":     indent is not None,
        "itemCount":      g["itemCount"],
        "amount":         g["totalAmount"],
        "workflowStatus": "Draft",
    }


# ══════════════════════════════════════════════════════════════════
# PUBLIC
# ══════════════════════════════════════════════════════════════════

def get_bulk_grn_reference(data, user_id, is_super=False):
    try:
        project, rights, _, _, err = _precheck(data, user_id, is_super, need_rows=False)
        if err:
            return err
        categories = sorted(
            ({"code": c.fixed_code, "name": c.category_name}
             for c in CategoryMaster.query.all() if (c.status or "Active") == "Active"),
            key=lambda c: (c["name"] or "").lower())
        vendors = sorted(
            ({"code": v.ledger_code, "name": v.ledger_name, "gstin": v.gstin}
             for v in Vendor.query.filter(Vendor.is_debtor.isnot(True)).all()
             if v.ledger_code and (v.status or "Active") == "Active"),
            key=lambda v: (v["name"] or "").lower())
        projects = [{"code": p.project_code, "name": p.client_name}
                    for p in Project.query.order_by(Project.project_code).all()
                    if p.project_code != project.project_code]
        orders = [{"orderNo": o.order_no, "orderDate": _fmt(o.order_date),
                   "receivedCategory": o.category_code, "itemCategory": o.sub_code,
                   "partyName": (o.vendor.ledger_name if o.vendor else None)}
                  for o in OrderMaster.query.filter(
                      OrderMaster.project_code == project.project_code,
                      OrderMaster.workflow_status == "Approved",
                      OrderMaster.category_code.in_(RECEIVED_CATEGORIES),
                  ).order_by(OrderMaster.id.desc()).limit(500).all()]
        return res("Reference data fetched", {
            "receivedCategories": [
                {"code": PURCHASE, "name": "Purchases", "party": "Vendor ledger code"},
                {"code": CUSTOMER_SUPPLY, "name": "Customer Supply", "party": None},
                {"code": SITE_TRANSFER, "name": "Site Transfer", "party": "From project code"},
            ],
            "itemCategories": categories,
            "vendors":        vendors,
            "projects":       projects,
            "approvedOrders": orders,
            "permissions":    {"canBackfill": rights["indent"] and rights["order"],
                               "indent": rights["indent"], "order": rights["order"]},
        }, 200)
    except Exception as e:
        return res(str(e), [], 500)


def validate_bulk_grn(data, user_id, is_super=False):
    try:
        project, rights, grns_raw, items_raw, err = _precheck(data, user_id, is_super)
        if err:
            return err
        grns, groups, orphans = _validate(grns_raw, items_raw, project, rights)
        return res("Validated", {
            "summary":     _summary(grns, groups, orphans),
            "grns":        [_public(g) for g in grns],
            "orphanItems": [_clean(i) for i in orphans],
        }, 200)
    except Exception as e:
        return res(str(e), [], 500)


def import_bulk_grn(data, user_id, is_super=False):
    try:
        project, rights, grns_raw, items_raw, err = _precheck(data, user_id, is_super)
        if err:
            return err
        grns, groups, orphans = _validate(grns_raw, items_raw, project, rights)

        created, failed = [], []

        def fail(members, msg):
            for m in members:
                m["valid"] = False
                m["errors"] = m["errors"] + [msg]
                failed.append(_public(m))

        # existing-PO GRNs: one transaction each
        for g in grns:
            if g["mode"] != "LINK":
                continue
            if not g["valid"]:
                failed.append(_public(g))
                continue
            try:
                msg = _recheck_link_balance(g)
                if msg:
                    fail([g], msg)
                    continue
                grn = _create_grn(g, g["_order"], project, user_id)
                db.session.commit()
                created.append(_row(g, grn, g["_order"], None))
            except Exception as e:
                db.session.rollback()
                fail([g], f"Could not save: {e}")

        # backfill groups: Indent + PO + GRNs in one transaction
        for members in groups.values():
            if not all(m["valid"] for m in members):
                failed.extend(_public(m) for m in members)
                continue
            try:
                indent, order, grn_rows = _create_backfill(members, project, user_id)
                db.session.commit()
                created.extend(_row(m, grn, order, indent) for m, grn in zip(members, grn_rows))
            except Exception as e:
                db.session.rollback()
                fail(members, f"Could not save: {e}")

        order_index = {g["grnRef"]: i for i, g in enumerate(grns)}
        created.sort(key=lambda r: order_index.get(r["grnRef"], 0))
        failed.sort(key=lambda r: order_index.get(r["grnRef"], 0))

        backfilled = {c["orderNo"] for c in created if c["backfilled"]}
        msg = (f"{len(created)} GRN{'' if len(created) == 1 else 's'} created as Draft"
               f" ({len(backfilled)} Indent + PO backfilled)")
        if failed or orphans:
            msg += f", {len(failed)} need correction"
        return res(msg, {
            "created":     created,
            "failed":      failed,
            "orphanItems": [_clean(i) for i in orphans],
            "summary": {
                "createdCount":    len(created),
                "linkedCount":     sum(1 for c in created if not c["backfilled"]),
                "backfilledPos":   len(backfilled),
                "failedCount":     len(failed),
                "createdAmount":   round(sum(c["amount"] for c in created), 2),
            },
            "nextStep": "Approve each backfilled Indent, then its PO, then submit the GRN.",
        }, 200)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)

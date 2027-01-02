"""
GRN from a supplier's document: reads it, finds vendor, order and order lines, compares, and proposes the form's values.

    start_read(...)      after the upload: checks the file and the rights, reads in the background (one AI call at most)
    rematch(...)         the user picked another vendor or order: compared again, no AI call
    decide(...)          called by create_grn in its own transaction: what was saved, and how it differs from the proposal
    discard(...)         the user closed the window without using it

Nothing here creates or changes a GRN, an order or stock. Saving goes through create_grn with all its checks, and the
approval path after it. The AI sees only the uploaded file: vendors, orders and rates of the ERP are never sent.
"""
import json
import logging
from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, or_
from sqlalchemy.orm import selectinload

from app.extensions import db
from app.models.aiUsage import AiSuggestion
from app.models.companies import Company
from app.models.grnMaster import GrnMaster
from app.models.item import Item
from app.models.orderMaster import OrderItem, OrderMaster
from app.models.vendor import Vendor
from app.modules.ai import gateway, jobs, sarvam, usage
from app.modules.ai.documents import SUPPLIER_DOCUMENT, check_document, extract_document_data, mark, near
from app.modules.ai.records import analyse_price_variation, convert, line_key, match_existing_records, match_lines
from app.modules.ai.usage import AiError
from app.modules.traceability.access import TraceAccess
from app.modules.work_flow import is_creator

log = logging.getLogger(__name__)

MODULE, PAGE, ORDER_PAGE = "grn", "goods_received_note", "order"
DEAD = ("Rejected", "Cancelled")
OLD_RATES, REMEMBER = 5, 50          # earlier order rates to compare with; earlier documents of a vendor to learn from
# form field: field of the document
FORM = {"challanNo": "challan_no", "challanDate": "challan_date", "partyBillNo": "invoice_no", "partyBillDate": "invoice_date",
        "deliverVehicleNo": "vehicle_no", "deliveredConcern": "transporter"}


# ── rights ───────────────────────────────────────────────────────

def _check_rights(project_code, user_id):
    """The same as for typing a GRN: EDIT on the page (the project guard has checked it) and GRN creator."""
    if not project_code:
        raise AiError("projectCode required", 400)
    if not is_creator(project_code, PAGE, user_id):
        raise AiError("You are not GRN creator", 403)


def status():
    """For the button. Makes no AI call."""
    if not usage.settings()["grn_enabled"]:
        return {"available": False, "reason": "Reading documents is switched off for GRN."}
    ready = sarvam.available()
    return {"available": ready, "reason": None if ready else gateway.NOT_SET_UP}


# ── reading ──────────────────────────────────────────────────────

def start_read(file, project_code, user_id, careful=False):
    _check_rights(project_code, user_id)
    state = status()
    if not state["available"]:
        raise AiError(state["reason"], 503)
    if not file or not file.filename:
        raise AiError("Please choose a file", 400)
    data, name = file.read(), file.filename
    check_document(data, name)
    return jobs.start(_read, user_id, data, name, project_code, user_id, careful)


def _read(data, name, project_code, user_id, careful):
    read = extract_document_data(SUPPLIER_DOCUMENT, data, name, user_id=user_id, module=MODULE, project_code=project_code, careful=careful)
    result = compare(read.fields, read.marks, project_code, user_id, file_hash=read.file_hash)
    row = AiSuggestion(user_id=user_id, module=MODULE, project_code=project_code, usage_id=read.usage_id, file_name=name[-200:], file_hash=read.file_hash,
                       document={"fields": read.fields, "marks": read.marks}, proposal=_proposal(result))
    db.session.add(row)
    db.session.commit()
    return {"suggestionId": row.uuid, "model": read.model, "saved": read.saved, "careful": careful,
            "document": read.fields, "marks": read.marks, **result}


def rematch(suggestion_id, project_code, user_id, vendor_id=None, order_id=None):
    _check_rights(project_code, user_id)
    row = _own(suggestion_id, project_code, user_id)
    doc = row.document
    return {"suggestionId": row.uuid, **compare(doc["fields"], doc["marks"], project_code, user_id, _int(vendor_id), _int(order_id), row.file_hash)}


def _own(suggestion_id, project_code, user_id):
    row = AiSuggestion.query.filter_by(uuid=str(suggestion_id or ""), module=MODULE).first()
    if not row or row.user_id != int(user_id) or row.project_code != project_code:
        raise AiError("This reading is not known. Please upload the document again.", 404)
    return row


def _int(value):
    try:
        return int(value) if value else None
    except (TypeError, ValueError):
        return None


def _proposal(result):
    """Only what the form sends back when it is saved: that can be compared."""
    return {"form": {k: result["form"][k] for k in ("vendorId", "orderId", *FORM)}, "lines": [{"no": x["no"], "orderItemId": x["orderItemId"], "qty": x["receivedQty"]} for x in result["lines"]]}


# ── comparing ────────────────────────────────────────────────────

def compare(doc, marks, project_code, user_id, vendor_id=None, order_id=None, file_hash=None):
    """Everything the review window shows. vendor_id / order_id: chosen by the user."""
    checks = []

    def say(level, text, line=None):      # stop = the ERP will not save it like this | check | info
        checks.append({"level": level, "text": text, "line": line})

    vendor, vendor_mark, vendors = _vendor(doc, project_code, vendor_id)
    orders = _orders(vendor, project_code)
    known = _remembered(vendor)
    received = _received(orders)
    order, order_mark = _order(doc, orders, order_id, known, received)
    rows = _order_rows(order)
    prices = order is not None and TraceAccess(user_id).can_view((ORDER_PAGE,), [project_code])
    lines = _lines(doc, marks, rows, known)

    _check_header(say, doc, vendor, vendors, order, orders, project_code, file_hash)
    _check_quantities(say, lines, rows, received)
    if prices:
        _check_prices(say, lines, {r["id"]: r for r in rows}, order, user_id)
    _check_totals(say, doc)
    return {
        "vendor": {"id": vendor.id if vendor else None, "mark": vendor_mark, "options": [_vendor_out(v) for v in vendors]},
        "order": {"id": order.id if order else None, "mark": order_mark,
                  "options": [{"id": o.id, "orderNo": o.order_no, "orderDate": o.order_date.isoformat() if o.order_date else None} for o in orders]},
        "orderLines": [{"orderItemId": r["id"], "itemCode": r["code"], "itemName": r["name"], "unit": r["unit"], "orderQty": float(r["qty"]),
                        "receivedQty": float(received[r["id"]]), "balanceQty": float(r["qty"] - received[r["id"]]),
                        **({"rate": float(r["rate"] or 0)} if prices else {})} for r in rows],
        "lines": lines, "checks": checks, "form": _form(doc, vendor, order), "pricesChecked": prices,
    }


def _vendor_out(v):
    return {"id": v.id, "name": v.ledger_name, "gstin": v.gstin, "code": v.ledger_code}


def _vendor(doc, project_code, chosen):
    """(vendor, mark, options). GSTIN first: a name is written in many ways, a GSTIN in one."""
    every = Vendor.query.filter(or_(Vendor.is_debtor.is_(False), Vendor.is_debtor.is_(None))).all()
    gstin = doc.get("supplier_gstin")
    same = [v for v in every if gstin and (v.gstin or "").strip().upper() == gstin]
    alike = match_existing_records(doc.get("supplier_name"), every, lambda v: v.ledger_name)
    options = list({v.id: v for v in [*same, *(v for _, v in alike)]}.values())
    if chosen:
        vendor = next((v for v in every if v.id == chosen), None)
        if vendor is None:
            raise AiError("This vendor is not in the list", 400)
        return vendor, mark(100, "Chosen by you"), options if vendor in options else [vendor, *options]
    if same:
        # one GSTIN on several ledgers: the one this project orders from
        with_orders = {i for i, in db.session.query(OrderMaster.vendor_id).filter(OrderMaster.project_code == project_code,
                                                                                OrderMaster.vendor_id.in_([v.id for v in same]))}
        best = next((v for v in same if v.id in with_orders), same[0])
        return best, mark(99 if len(same) == 1 else 70, "Same GSTIN" if len(same) == 1 else "Several vendors have this GSTIN"), options
    if alike:
        score, best = alike[0]
        tie = len(alike) > 1 and alike[1][0] >= score - 0.05
        return best, mark(min(round(score * 100), 60 if tie else 82), "Several vendors have a similar name" if tie else "Found by name only"), options
    return None, mark(0, "No vendor with this GSTIN or name in the ERP"), []


def _orders(vendor, project_code):
    """The orders the GRN form offers: approved, of this vendor, in this project."""
    if vendor is None:
        return []
    return (OrderMaster.query.filter(OrderMaster.vendor_id == vendor.id, OrderMaster.project_code == project_code, OrderMaster.workflow_status == "Approved")
            .options(selectinload(OrderMaster.items).options(selectinload(OrderItem.item).selectinload(Item.unit), selectinload(OrderItem.asset)))
            .order_by(OrderMaster.id.desc()).all())


def _order_no(text):
    return "".join(c for c in (text or "").upper() if c.isalnum())


def _order(doc, orders, chosen, known, received):
    if chosen:
        order = next((o for o in orders if o.id == chosen), None)
        return order, mark(100, "Chosen by you") if order else mark(0, "Please choose the order")
    if not orders:
        return None, mark(0, "No approved order of this vendor in this project")
    wanted = _order_no(doc.get("po_no"))
    if wanted:
        for o in orders:
            if _order_no(o.order_no) == wanted:
                return o, mark(98, "Order number on the document")
    best, best_score = None, 0
    for o in orders:
        open_rows = [r for r in _order_rows(o) if r["qty"] > received[r["id"]]]
        found = match_lines(doc["lines"], open_rows, known) if open_rows and doc["lines"] else []
        score = sum(m[1] for m in found if m) / len(doc["lines"]) if found else 0
        if score > best_score:
            best, best_score = o, score
    if best:
        other = " The document names another order number." if wanted else ""
        return best, mark(min(round(best_score), 50 if wanted else 80), "Chosen by the items." + other)
    return None, mark(0, "None of the open orders has these items")


def _received(orders):
    """{order item id: quantity on GRNs so far}"""
    from app.modules.resources.grn.service import _pre_received_qty_bulk
    return _pre_received_qty_bulk([oi.id for o in orders for oi in o.items])


def _order_rows(order):
    rows = []
    for oi in order.items if order else ():
        thing = oi.asset if oi.is_asset else oi.item
        rows.append({"id": oi.id, "code": oi.asset_code if oi.is_asset else oi.item_code, "isAsset": bool(oi.is_asset), "note": oi.custom_note,
                     "name": (getattr(thing, "asset_name", None) if oi.is_asset else getattr(thing, "item_name", None)) or "",
                     "unit": thing.unit.unit_name if thing is not None and thing.unit else None, "hsn": getattr(thing, "hsn_sac", None),
                     "qty": Decimal(str(oi.qty or 0)), "rate": oi.rate, "gst": oi.gst_percent})
    return rows


def _remembered(vendor):
    """{words of a description: item code}, from documents of this vendor that people checked and saved. The newest wins."""
    if vendor is None:
        return {}
    pairs = {}
    rows = (AiSuggestion.query.filter(AiSuggestion.module == MODULE, AiSuggestion.party_id == vendor.id, AiSuggestion.decision.in_(("accepted", "corrected")))
            .order_by(AiSuggestion.id.desc()).limit(REMEMBER))
    for row in rows:
        for pair in (row.saved or {}).get("pairs", []):
            pairs.setdefault(line_key(pair["description"]), pair["itemCode"])
    return pairs


def _lines(doc, marks, rows, known):
    by_id, out = {r["id"]: r for r in rows}, []
    found = match_lines(doc["lines"], rows, known) if rows else [None] * len(doc["lines"])
    for n, (line, hit) in enumerate(zip(doc["lines"], found), 1):
        row = by_id[hit[0]] if hit else None
        qty = convert(line["qty"], line["unit"], row["unit"]) if row else None
        changed = qty is not None and qty != line["qty"]
        if row and qty is None and line["qty"] is not None and not (line["unit"] and row["unit"]):
            qty = line["qty"]                                    # one side names no unit: the same one is meant, to be checked
        out.append({
            "no": n, "description": line["description"], "hsn": line["hsn"], "docQty": line["qty"], "docUnit": line["unit"], "rate": line["rate"],
            "gstPercent": line["gst_percent"], "amount": line["amount"], "orderItemId": row["id"] if row else None,
            "match": mark(hit[1], hit[2]) if hit else mark(0, "Not found on the order"),
            "receivedQty": qty, "converted": f"{line['qty']:g} {line['unit']} = {qty:g} {row['unit']}" if changed else None,
            "marks": {k: marks[f"lines.{n}.{k}"] for k in ("description", "qty", "unit", "rate", "gst_percent", "amount") if f"lines.{n}.{k}" in marks},
        })
    return out


def _form(doc, vendor, order):
    form = {name: doc.get(field) for name, field in FORM.items()}
    form.update(vendorId=vendor.id if vendor else None, orderId=order.id if order else None)
    if vendor:
        form.update(partyAddress=vendor.registered_address or vendor.corporate_address, partyGstn=vendor.gstin)
    if order:
        form.update(receivedCategory=order.category_code, itemCategory=order.sub_code, costHead=order.cost_head,
                    orderDate=order.order_date.isoformat() if order.order_date else None)
    return form


# ── checks ───────────────────────────────────────────────────────

def _check_header(say, doc, vendor, options, order, orders, project_code, file_hash):
    if vendor is None:
        say("stop", "The supplier is not in the vendor list. Choose the vendor, or ask for it to be added.")
    else:
        ours, theirs = (vendor.gstin or "").strip().upper(), doc.get("supplier_gstin")
        if ours and theirs and ours != theirs:
            say("check", f"The GSTIN on the document ({theirs}) is not the one of {vendor.ledger_name} in the ERP ({ours}).")
        if not orders:
            say("stop", f"{vendor.ledger_name} has no approved order in this project, so a GRN cannot be made.")
        elif order is None:
            say("stop", "Please choose the order this delivery belongs to.")
    if order is not None:
        if doc.get("po_no") and _order_no(doc["po_no"]) != _order_no(order.order_no):
            say("check", f"The document names order {doc['po_no']}, but order {order.order_no} is chosen.")
        day = min((d for d in (doc.get("invoice_date"), doc.get("challan_date")) if d), default=None)
        if day and order.order_date and day < order.order_date.isoformat():
            say("check", f"The document is older than the order ({order.order_date:%d-%m-%Y}).")
    gstins = {(g or "").strip().upper() for g, in db.session.query(Company.gstn)} - {""}
    if doc.get("buyer_gstin") and gstins and doc["buyer_gstin"][2:12] not in {g[2:12] for g in gstins}:      # the PAN inside: other states are ours too
        say("check", f"The document is billed to {doc.get('buyer_name') or 'somebody else'} ({doc['buyer_gstin']}), not to our company.")
    if vendor is not None:
        for column, number, what in ((GrnMaster.party_bill_no, doc.get("invoice_no"), "Bill"), (GrnMaster.challan_no, doc.get("challan_no"), "Challan")):
            if number:
                twins = [no for no, in db.session.query(GrnMaster.grn_no).filter(
                    GrnMaster.project_code == project_code, GrnMaster.vendor_id == vendor.id, func.upper(func.trim(column)) == number.strip().upper(),
                    GrnMaster.workflow_status.notin_(DEAD)).limit(3)]
                if twins:
                    say("check", f"{what} {number} of this vendor is already on GRN {', '.join(twins)}.")
    if file_hash:
        used = (AiSuggestion.query.join(GrnMaster, GrnMaster.id == AiSuggestion.record_id)
                .filter(AiSuggestion.module == MODULE, AiSuggestion.file_hash == file_hash, AiSuggestion.project_code == project_code,
                        GrnMaster.workflow_status.notin_(DEAD)).first())
        if used:
            say("check", f"This same file was already used for GRN {used.record_no}.")


def _check_quantities(say, lines, rows, received):
    if not lines:
        say("check", "No goods lines were found on the document. Enter the quantities by hand.")
    by_id, total = {r["id"]: r for r in rows}, {}
    for x in lines:
        row = by_id.get(x["orderItemId"])
        if row is None:
            if rows:
                say("check", f"Line {x['no']} ({x['description']}) is not on the order.", x["no"])
            continue
        if x["receivedQty"] is None and x["docQty"] is not None:
            say("check", f"Line {x['no']}: the document has {x['docUnit'] or 'no unit'}, the order has {row['unit'] or 'no unit'}. Enter the quantity by hand.", x["no"])
        elif x["receivedQty"] is not None:
            total[row["id"]] = total.get(row["id"], 0) + x["receivedQty"]
            if x["converted"]:
                say("info", f"Line {x['no']}: {x['converted']}.", x["no"])
    if rows:
        for row_id, qty in total.items():
            row = by_id[row_id]
            balance = float(row["qty"] - received[row_id])
            if qty > balance + 1e-6:
                say("stop", f"{row['name']}: the document has {qty:g} {row['unit'] or ''}, but only {max(balance, 0):g} is left on the order "
                            f"(ordered {float(row['qty']):g}, received before {float(received[row_id]):g}).",
                    next(x["no"] for x in lines if x["orderItemId"] == row_id))
        missing = [r["name"] for r in rows if r["id"] not in total and r["qty"] > received[r["id"]]]
        if missing and total:
            say("info", f"Still open on the order, not on this document: {', '.join(missing[:5])}{' …' if len(missing) > 5 else ''}.")


def _check_prices(say, lines, by_id, order, user_id):
    """Only for users who may see order rates."""
    limit = _price_limit()
    codes = {by_id[x["orderItemId"]]["code"] for x in lines if x["orderItemId"] and not by_id[x["orderItemId"]]["isAsset"]}
    earlier = _earlier_rates(codes, order.id, user_id)
    for x in lines:
        row = by_id.get(x["orderItemId"])
        if row is None or x["rate"] is None:
            continue
        per = convert(1, x["docUnit"], row["unit"]) if x["docUnit"] and row["unit"] else 1
        if not per:
            continue
        rate, agreed = round(x["rate"] / per, 4), float(row["rate"] or 0)
        if agreed and not near(rate, agreed, 0.5, 0.01):
            say("check", f"{row['name']}: the rate is ₹{rate:,.2f} on the document and ₹{agreed:,.2f} on the order.", x["no"])
        if x["gstPercent"] is not None and row["gst"] is not None and abs(x["gstPercent"] - float(row["gst"])) > 0.01:
            say("check", f"{row['name']}: GST is {x['gstPercent']:g}% on the document and {float(row['gst']):g}% on the order.", x["no"])
        seen = analyse_price_variation(rate, earlier.get(row["code"], []), limit)
        if seen and seen["unusual"]:
            say("check", f"{row['name']}: ₹{rate:,.2f} is {abs(seen['percent']):g}% {'more' if seen['percent'] > 0 else 'less'} than on earlier orders (usually ₹{seen['usual']:,.2f}).", x["no"])


def _price_limit():
    """The Financial Advisor's limit for a price rise, so that both call the same price unusual."""
    from app.modules.finance.advisor import settings
    return settings.load()["price_rise_percent"]


def _earlier_rates(codes, order_id, user_id):
    """{item code: the last rates on other approved orders}, from projects whose orders the user may see."""
    if not codes:
        return {}
    allowed = TraceAccess(user_id).projects_for_pages((ORDER_PAGE,))
    newest = func.row_number().over(partition_by=OrderItem.item_code, order_by=OrderMaster.id.desc()).label("newest")
    q = (db.session.query(OrderItem.item_code, OrderItem.rate, newest).join(OrderMaster, OrderMaster.id == OrderItem.order_id)
         .filter(OrderItem.item_code.in_(codes), OrderMaster.id != order_id, OrderMaster.workflow_status == "Approved", OrderItem.rate > 0))
    if allowed is not None:
        q = q.filter(OrderMaster.project_code.in_(allowed or [""]))
    q, out = q.subquery(), {}
    for code, rate in db.session.query(q.c.item_code, q.c.rate).filter(q.c.newest <= OLD_RATES):
        out.setdefault(code, []).append(rate)
    return out


def _check_totals(say, doc):
    amounts = [x["amount"] for x in doc["lines"]]
    other = doc.get("other_charges") or 0
    if amounts and None not in amounts and doc.get("taxable_total") is not None:
        if not any(near(sum(amounts) + extra, doc["taxable_total"], 0.1, 2) for extra in (0, other)):
            say("check", f"The lines add up to ₹{sum(amounts):,.2f}, but the document says ₹{doc['taxable_total']:,.2f} before tax. A line may be missing.")
    if None not in (doc.get("taxable_total"), doc.get("gst_total"), doc.get("grand_total")):
        base = doc["taxable_total"] + doc["gst_total"]
        if not any(near(base + extra, doc["grand_total"], 0.1, 2) for extra in (0, other)):
            say("check", f"Value and GST make ₹{base:,.2f}, but the total on the document is ₹{doc['grand_total']:,.2f}.")


# ── audit ────────────────────────────────────────────────────────

def decide(suggestion_id, grn, data, items, user_id):
    """
    Keep what the user saved beside what was proposed. Runs in create_grn's transaction, inside a savepoint: trail and GRN are
    saved together, and a problem with the trail never stops a GRN.
    """
    try:
        with db.session.begin_nested():
            row = _own(suggestion_id, grn.project_code, user_id)
            if row.record_id:
                return
            form = {name: _plain(data.get(name)) for name in row.proposal["form"]}
            quantities = {}
            for item in items:
                key = str(item.get("orderItemId"))
                quantities[key] = quantities.get(key, 0) + float(item.get("currentReceivedQty") or 0)
            proposed = {}
            for line in row.proposal["lines"]:
                if line["orderItemId"] and line["qty"]:
                    proposed[str(line["orderItemId"])] = proposed.get(str(line["orderItemId"]), 0) + line["qty"]
            changes = [{"field": k, "proposed": v, "saved": form[k]} for k, v in row.proposal["form"].items() if _plain(v) != form[k]]
            changes += [{"field": f"quantity:{_item_code(k)}", "proposed": proposed.get(k), "saved": quantities.get(k)}
                        for k in {**proposed, **quantities} if abs(proposed.get(k, 0) - quantities.get(k, 0)) > 1e-6]
            row.saved = {"form": form, "quantities": quantities, "pairs": _pairs(row, data.get("aiPairs"), set(quantities))}
            # filling a field that the document does not have is no correction of the proposal
            row.changes, row.decision = changes, "corrected" if any(c["proposed"] not in (None, "") for c in changes) else "accepted"
            row.party_id, row.record_type, row.record_id, row.record_no = grn.vendor_id, "GRN", grn.id, grn.grn_no
            row.decided_at = datetime.utcnow()
    except AiError as exc:
        log.warning("GRN %s: AI suggestion %s not linked: %s", grn.grn_no, suggestion_id, exc)
    except Exception:
        log.exception("GRN %s: the AI audit trail was not saved", grn.grn_no)


def _plain(value):
    """Dates may come with a time, numbers as text, nothing as ""."""
    text = "" if value is None else str(value).strip()
    return text[:10] if len(text) > 10 and text[4:5] == "-" and text[10:11] in ("T", " ") else text


def _item_code(order_item_id):
    row = db.session.get(OrderItem, int(order_item_id))
    return (row.asset_code if row.is_asset else row.item_code) if row else order_item_id


def _pairs(row, sent, used):
    """Which line of the document the user saved as which item: {"1": order item id, …}. Learned for the vendor's next document."""
    try:
        sent = json.loads(sent) if isinstance(sent, str) else sent or {}
    except ValueError:
        sent = {}
    lines, out = row.document["fields"]["lines"], []
    for no, order_item_id in sent.items() if isinstance(sent, dict) else ():
        if str(no).isdigit() and 1 <= int(no) <= len(lines) and str(order_item_id) in used and lines[int(no) - 1]["description"]:
            out.append({"description": lines[int(no) - 1]["description"], "itemCode": _item_code(order_item_id)})
    return out


def discard(suggestion_id, project_code, user_id):
    row = _own(suggestion_id, project_code, user_id)
    if row.decision == "open":
        row.decision, row.decided_at = "discarded", datetime.utcnow()
        db.session.commit()

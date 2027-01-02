from app.utils.date_utils import created_ts
from decimal import Decimal
from sqlalchemy.exc import SQLAlchemyError
from app.extensions import db
from app.utils.pagination import paginate_query
from datetime import datetime
import uuid as _uuid

from app.models.budget import BudgetMaster, BudgetItem, BudgetItemCCCode, BudgetItemCCCodeEntry
from app.models.ogSaleOrder import OgSaleOrderMaster, OgSaleOrderItem, OgSaleOrderBoqItem
from app.models.cc_code import CCCode
from app.models.category_group import GroupMaster
from app.response import res
from app.models.user import User
from app.modules.communication import whatsapp_events as wa
from app.modules.work_flow import (
    is_creator,
    is_current_approver,
    get_first_approver,
    get_next_approver,
    get_gap_level,
    create_history,
    get_history,
    get_approval_steps,
    get_my_approval_status,
)
from app.utils.row_lock import locked

_MODULE = "budget_master"


# ══════════════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════════════

def _fmt_date(d):
    if d is None:
        return None
    if isinstance(d, datetime):
        return d.strftime("%Y-%m-%d %H:%M")
    return d.strftime("%Y-%m-%d")


def _parse_date(val):
    if not val:
        return None
    try:
        return datetime.strptime(str(val).strip(), "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def _generate_budget_no():
    db.session.execute(db.text("SELECT pg_advisory_xact_lock(780000)"))
    last = (
        db.session.query(BudgetMaster.budget_no)
        .order_by(BudgetMaster.id.desc())
        .first()
    )
    if last:
        try:
            num = int(last[0][3:])
        except Exception:
            num = 0
    else:
        num = 0
    return f"BDG{str(num + 1).zfill(4)}"


def _live_cc(ids):
    """{cc_id: (code, name)} from the CC master — one query."""
    ids = {int(i) for i in ids if i not in (None, "")}
    if not ids:
        return {}
    return {c.id: (c.cc_code, c.cc_name)
            for c in CCCode.query.with_entities(CCCode.id, CCCode.cc_code, CCCode.cc_name)
                                 .filter(CCCode.id.in_(ids)).all()}


def _serialize_cc_codes(cc_lines, live=None):
    live = live or {}
    return [
        {
            "id":        line.id,
            "ccCodeId":  line.cc_code_id,
            # current code / name from the master (the saved copy if the CC is gone)
            "ccCode":    live.get(line.cc_code_id, (line.cc_code, None))[0] or line.cc_code,
            "ccName":    live.get(line.cc_code_id, (None, line.cc_name))[1] or line.cc_name,
            "ccValue":   float(line.cc_value or 0),
            "ccTotal":   float(line.cc_total  or 0),
            "entries": [
                {
                    "id":          e.id,
                    "slNo":        e.sl_no,
                    "description": e.description,
                    "amount":      float(e.amount) if e.amount is not None else None,
                }
                for e in line.entries
            ],
        }
        for line in cc_lines
    ]


def _serialize_items(items, live=None, sale_order_id=None):
    """
    Budget lines with their sale-order link, type and unit. A line saved
    without its link (older edits dropped it) is matched to its sale order's
    line by item code when that match is unique; the next save stores the
    link and unit back. Two batched lookups, no per-row queries.
    """
    by_id_so = {i.og_sale_order_item_id for i in items if i.og_sale_order_item_id}
    by_id_boq = {i.og_sale_order_boq_item_id for i in items if i.og_sale_order_boq_item_id}
    unlinked_codes = {i.item_code for i in items
                      if i.item_code and not i.og_sale_order_item_id and not i.og_sale_order_boq_item_id}

    def _load(model, ids):
        q = db.session.query(model.id, model.item_code, model.unit)
        conds = []
        if ids:
            conds.append(model.id.in_(ids))
        if unlinked_codes and sale_order_id:
            conds.append(db.and_(model.og_sale_order_id == sale_order_id, model.item_code.in_(unlinked_codes)))
        return q.filter(db.or_(*conds)).all() if conds else []

    so_rows, boq_rows = _load(OgSaleOrderItem, by_id_so), _load(OgSaleOrderBoqItem, by_id_boq)
    so_unit = {r.id: r.unit for r in so_rows}
    boq_unit = {r.id: r.unit for r in boq_rows}
    by_code = {}
    for typ, rows in (("non_boq", so_rows), ("boq", boq_rows)):
        for r in rows:
            if r.item_code in unlinked_codes:
                by_code.setdefault(r.item_code, []).append((typ, r.id, r.unit))

    out = []
    for item in items:
        if item.og_sale_order_boq_item_id:
            typ, link, unit = "boq", item.og_sale_order_boq_item_id, item.unit or boq_unit.get(item.og_sale_order_boq_item_id)
        elif item.og_sale_order_item_id:
            typ, link, unit = "non_boq", item.og_sale_order_item_id, item.unit or so_unit.get(item.og_sale_order_item_id)
        else:
            hits = by_code.get(item.item_code) or []
            typ, link, unit = (hits[0][0], hits[0][1], item.unit or hits[0][2]) if len(hits) == 1 \
                else ("", None, item.unit)
        out.append({
            "id":                item.id,
            # sale-order line link + type, so an edit keeps them
            "ogSaleOrderItemId": link,
            "type":              typ,
            "slNo":              item.sl_no,
            "itemCode":          item.item_code,
            "itemName":          item.item_name,
            "itemDescription":   item.item_description,
            "unit":              unit,
            "unitItem":          unit,
            "orderQty":          float(item.order_qty      or 0),
            "rate":              float(item.rate           or 0),
            "initialAmount":     float(item.initial_amount or 0),
            "totalCcCost":       float(item.total_cc_cost  or 0),
            "totalCost":         float(item.total_cost     or 0),
            "ccCodes":           _serialize_cc_codes(item.cc_codes, live),
        })
    return out


def _build_detail_payload(budget):
    overhead = budget.overhead_data or {"projectOverhead": [], "employeeOverhead": []}
    # one lookup for every CC on the budget: current code / name by CC id
    oh_rows = (overhead.get("projectOverhead") or []) + (overhead.get("employeeOverhead") or [])
    live = _live_cc([l.cc_code_id for it in budget.items for l in it.cc_codes]
                    + [r.get("ccCodeId") for r in oh_rows])

    def _oh(rows):
        out = []
        for r in rows or []:
            try:
                cid = int(r.get("ccCodeId"))
            except (TypeError, ValueError):
                cid = None
            code, name = live.get(cid, (None, None))
            out.append({**r, "ccCode": code or r.get("ccCode"), "ccName": name or r.get("ccName"),
                        "savedCcName": r.get("ccName")})   # as budgeted (follows renames on realign)
        return out
    return {
        "id":                  budget.id,
        "budgetNo":            budget.budget_no,
        "budgetUuid":          budget.budget_uuid,
        "budgetDate":          _fmt_date(budget.budget_date),
        "saleOrderId":         budget.sale_order_id,
        "saleOrderNo":         budget.sale_order_no,
        "saleOrderTitle":      budget.sale_order_title,
        "projectCode":         budget.project_code,
        "remarks":             budget.remarks,
        "orderValueExclGst":   float(budget.order_value_excl_gst or 0),
        "totalInitialCost":    float(budget.total_initial_cost or 0),
        "totalCcCost":         float(budget.total_cc_cost      or 0),
        "grandTotal":          float(budget.grand_total        or 0),
        "projectOverhead":     _oh(overhead.get("projectOverhead")),
        "employeeOverhead":    _oh(overhead.get("employeeOverhead")),
        "workflowStatus":      budget.workflow_status,
        "currentLevel":        budget.current_level,
        "locked":              budget.locked,
        "createdBy":           budget.creator.username   if budget.creator   else None,
        "createdAt":           _fmt_date(budget.created_at),
        "submittedBy":         budget.submitter.username if budget.submitter else None,
        "submittedAt":         _fmt_date(budget.submitted_at),
        "approvedBy":          budget.approver.username  if budget.approver  else None,
        "finalApprovedAt":     _fmt_date(budget.final_approved_at),
        "rejectedBy":          budget.rejector.username  if budget.rejector  else None,
        "rejectedAt":          _fmt_date(budget.rejected_at),
        "items":               _serialize_items(budget.items, live, budget.sale_order_id),
    }


# ══════════════════════════════════════════════════════════════════
# LOOKUP — Sale Orders for dropdown
# ══════════════════════════════════════════════════════════════════

def get_sale_orders_for_dropdown(args):
    try:
        project_code = args.get("projectCode")
        if not project_code:
            return res("projectCode required", [], 400)

        rows = (
            OgSaleOrderMaster.query
            .filter(
                OgSaleOrderMaster.project_code    == project_code,
                OgSaleOrderMaster.workflow_status == "Approved",
                OgSaleOrderMaster.status          == "Active",
            )
            .order_by(OgSaleOrderMaster.id.desc())
            .all()
        )

        result = [
            {
                "id":            row.id,
                "erpDocNumber": row.erp_no,
                "orderNo":       row.order_no,
                "orderTitle":    row.order_title,
                "totalAmount":   float(row.total_amount or 0),
            }
            for row in rows
        ]

        return res("Sale orders fetched", result, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# LOOKUP — Items of a Sale Order
# ══════════════════════════════════════════════════════════════════

def get_sale_order_items(so_id):
    try:
        og_so = OgSaleOrderMaster.query.get(so_id)
        if not og_so:
            return res("Sale order not found", [], 404)

        def _serialize(item, item_type):
            return {
                "id":              item.id,
                "type":            item_type,
                "slNo":            item.sl_no,
                "itemCode":        item.item_code,
                "itemName":        item.item_name,
                "itemDescription": item.item_description,
                "unit":            item.unit,
                "orderQty":        float(item.order_qty  or 0),
                "rate":            float(item.rate        or 0),
                "amount":          float(item.amount      or 0),
            }

        items = [_serialize(item, "non_boq") for item in og_so.items] + \
                [_serialize(item, "boq")     for item in og_so.boq_items]

        total_amount  = float(og_so.total_amount  or 0)
        gst_amount    = float(og_so.gst_amount    or 0)
        order_value_excl_gst = round(total_amount - gst_amount, 2)

        return res("Sale order items fetched", {
            "saleOrderId":         og_so.id,
            "erpDocNumber":       og_so.erp_no,
            "orderTitle":          og_so.order_title,
            "orderValueExclGst":   order_value_excl_gst,
            "items":               items,
        }, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# LOOKUP — CC Codes
# ══════════════════════════════════════════════════════════════════

# Budget sections come from the master: Group / Sub Group → "Budget section"
# (see app/modules/master/budget_sections.py). No names or codes are used.
BUDGET_SECTIONS = ("Direct Expenses", "Project Overhead", "Employee Overhead")


def _budget_section_resolver():
    from app.modules.master.budget_sections import section_resolver
    return section_resolver()


def budget_section_codes():
    """{section: [cc_code, ...]} of active, non-system CCs — shared with reports."""
    resolve, _ = _budget_section_resolver()
    out = {name: [] for name in BUDGET_SECTIONS}
    for cc in (CCCode.query.filter(CCCode.status == "Active", CCCode.is_system.isnot(True))
               .order_by(CCCode.cc_code).all()):
        sec = resolve(cc)
        if sec:
            out[sec].append(cc.cc_code)
    return out


def budget_amounts_by_cc(budget_ids=None, budgets=None):
    """
    {current cc_code: amount} for budgets — direct CC lines (cc_total) plus the
    overhead estimates. Matched by CC id and reported under the CC's CURRENT
    code, so a CC renamed or re-coded in the master after the budget was made
    still meets its actuals. The code saved on the budget is only a fallback
    for a CC that no longer exists. DRCW (the screen's auto-sum of the other
    direct CCs) is skipped so it is never counted twice.
    """
    from collections import defaultdict
    if budgets is None:
        budgets = BudgetMaster.query.filter(BudgetMaster.id.in_(budget_ids or [-1])).all()
    ids = [b.id for b in budgets]
    raw = []                                   # (cc_id, saved_code, amount)
    if ids:
        raw += (db.session.query(BudgetItemCCCode.cc_code_id, BudgetItemCCCode.cc_code,
                                 db.func.sum(BudgetItemCCCode.cc_total))
                .join(BudgetItem, BudgetItem.id == BudgetItemCCCode.budget_item_id)
                .filter(BudgetItem.budget_id.in_(ids))
                .group_by(BudgetItemCCCode.cc_code_id, BudgetItemCCCode.cc_code).all())
    for b in budgets:
        od = b.overhead_data or {}
        for e in (od.get("projectOverhead") or []) + (od.get("employeeOverhead") or []):
            try:
                cid = int(e.get("ccCodeId")) if e.get("ccCodeId") not in (None, "") else None
            except (TypeError, ValueError):
                cid = None
            raw.append((cid, e.get("ccCode"), e.get("estimatedCost")))
    live = {}
    cids = {r[0] for r in raw if r[0]}
    if cids:
        live = dict(db.session.query(CCCode.id, CCCode.cc_code).filter(CCCode.id.in_(cids)).all())
    out = defaultdict(Decimal)
    for cid, saved, amt in raw:
        code = (live.get(cid) or saved or "").strip().upper()
        if code and code != "DRCW":
            out[code] += Decimal(str(amt or 0))
    return out


def get_cc_codes_list(args):
    try:
        section_filter = args.get("group")  # optional: "Direct Expenses", "Project Overhead", ...
        resolve, placement = _budget_section_resolver()

        rows = (CCCode.query
                .filter(CCCode.status == "Active")
                .filter(CCCode.is_system.isnot(True))
                .order_by(CCCode.cc_code).all())

        result = []
        for row in rows:
            section = resolve(row)
            if section_filter and section != section_filter:
                continue
            pl_group, pl_sub = placement(row)
            result.append({
                "id":           row.id,
                "ccCode":       row.cc_code,
                "ccName":       row.cc_name,
                # budget section (what the budget form groups by); falls back
                # to the P&L group for CCs outside the three sections
                "groupName":    section or pl_group,
                "section":      section,
                "groupId":      row.pl_group_id if row.pl_linked and row.pl_group_id else row.group_id,
                "plGroupName":  pl_group,
                "plSubGroup":   pl_sub,
                "categoryCode": row.category_code,
                "categoryName": row.category.category_name if row.category else None,
            })

        return res("CC codes fetched", result, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 1. CREATE
# ══════════════════════════════════════════════════════════════════

def _clean_overhead(rows, cc_map):
    """Overhead rows as stored: only what the budget needs (CC id, its code /
    name copy, estimated cost), CC must exist; code / name taken from the master."""
    out = []
    for r in rows or []:
        try:
            cid = int(r.get("ccCodeId"))
        except (TypeError, ValueError):
            continue
        cc = cc_map.get(cid)
        if cc is None:
            continue
        out.append({"ccCodeId": cid, "ccCode": cc.cc_code, "ccName": cc.cc_name,
                    "estimatedCost": float(Decimal(str(r.get("estimatedCost") or 0)))})
    return out


def _write_budget_lines(budget, data):
    """
    (Re)builds the budget's items, CC lines and entries and its totals from the
    request — one CC lookup and one flush, instead of a query + flush per line.
    """
    items_raw = data.get("items", [])
    cc_ids = {int(c.get("ccCodeId")) for it in items_raw for c in it.get("ccCodes", [])
              if str(c.get("ccCodeId") or "").isdigit()}
    for key in ("projectOverhead", "employeeOverhead"):
        cc_ids |= {int(r.get("ccCodeId")) for r in data.get(key) or [] if str(r.get("ccCodeId") or "").isdigit()}
    cc_map = {c.id: c for c in CCCode.query.filter(CCCode.id.in_(cc_ids)).all()} if cc_ids else {}

    budget.overhead_data = {
        "projectOverhead":  _clean_overhead(data.get("projectOverhead"), cc_map),
        "employeeOverhead": _clean_overhead(data.get("employeeOverhead"), cc_map),
    }

    total_initial = Decimal("0")
    total_cc      = Decimal("0")
    for idx, item_data in enumerate(items_raw, start=1):
        order_qty      = Decimal(str(item_data.get("orderQty") or 0))
        rate           = Decimal(str(item_data.get("rate")     or 0))
        initial_amount = order_qty * rate

        is_boq = str(item_data.get("type", "")).lower() == "boq"
        budget_item = BudgetItem(
            og_sale_order_item_id      = None if is_boq  else (item_data.get("ogSaleOrderItemId") or None),
            og_sale_order_boq_item_id  = (item_data.get("ogSaleOrderItemId") or None) if is_boq else None,
            sl_no                      = item_data.get("slNo") or idx,
            item_code                  = item_data.get("itemCode") or None,
            item_name                  = item_data.get("itemName"),
            item_description           = item_data.get("itemDescription"),
            unit                       = item_data.get("unitItem") or item_data.get("unit"),
            order_qty                  = order_qty,
            rate                       = rate,
            initial_amount             = initial_amount,
        )

        item_cc_total = Decimal("0")
        for cc_data in item_data.get("ccCodes", []):
            try:
                cc_ref = cc_map.get(int(cc_data.get("ccCodeId")))
            except (TypeError, ValueError):
                cc_ref = None
            if not cc_ref:
                continue
            cc_value = Decimal(str(cc_data.get("ccValue") or 0))
            cc_total = order_qty * cc_value
            cc_line = BudgetItemCCCode(
                cc_code_id = cc_ref.id,
                cc_code    = cc_ref.cc_code,
                cc_name    = cc_ref.cc_name,
                cc_value   = cc_value,
                cc_total   = cc_total,
            )
            for entry_idx, entry_data in enumerate(cc_data.get("entries", []), start=1):
                cc_line.entries.append(BudgetItemCCCodeEntry(
                    sl_no       = entry_data.get("slNo") or entry_idx,
                    description = entry_data.get("description") or None,
                    amount      = entry_data.get("amount") or None,
                ))
            budget_item.cc_codes.append(cc_line)
            item_cc_total += cc_total

        budget_item.total_cc_cost = item_cc_total
        budget_item.total_cost    = initial_amount + item_cc_total
        budget.items.append(budget_item)

        total_initial += initial_amount
        total_cc      += item_cc_total

    budget.total_initial_cost = total_initial
    budget.total_cc_cost      = total_cc
    budget.grand_total        = total_initial + total_cc


def _delete_budget_lines(budget):
    """Removes items → CC lines → entries in three statements (no row-by-row loads)."""
    item_ids = db.session.query(BudgetItem.id).filter(BudgetItem.budget_id == budget.id)
    line_ids = db.session.query(BudgetItemCCCode.id).filter(BudgetItemCCCode.budget_item_id.in_(item_ids))
    BudgetItemCCCodeEntry.query.filter(BudgetItemCCCodeEntry.cc_code_line_id.in_(line_ids)) \
        .delete(synchronize_session=False)
    BudgetItemCCCode.query.filter(BudgetItemCCCode.budget_item_id.in_(item_ids)) \
        .delete(synchronize_session=False)
    BudgetItem.query.filter(BudgetItem.budget_id == budget.id).delete(synchronize_session=False)
    db.session.expire(budget, ["items"])


def create_budget(data, user_id):
    try:
        project_code = data.get("projectCode")
        if not project_code:
            return res("projectCode required", [], 400)

        allowed = is_creator(project_code, _MODULE, user_id)
        if not allowed:
            return res("You are not a Budget creator", [], 403)

        sale_order_id = data.get("saleOrderId")
        if not sale_order_id:
            return res("saleOrderId required", [], 400)

        og_so = OgSaleOrderMaster.query.get(int(sale_order_id))
        if not og_so:
            return res("Sale order not found", [], 404)

        budget_date = _parse_date(data.get("budgetDate"))
        if not budget_date:
            return res("budgetDate required (YYYY-MM-DD)", [], 400)

        items_raw = data.get("items", [])
        if not items_raw:
            return res("At least one item is required", [], 400)

        budget_no   = _generate_budget_no()
        budget_uuid = str(_uuid.uuid4())

        order_value_excl_gst = Decimal(str(data.get("orderValueExclGst") or 0))

        budget = BudgetMaster(
            budget_no            = budget_no,
            budget_uuid          = budget_uuid,
            budget_date          = budget_date,
            sale_order_id        = og_so.id,
            sale_order_no        = og_so.erp_no,
            sale_order_title     = og_so.order_title,
            project_code         = project_code,
            remarks              = data.get("remarks") or None,
            order_value_excl_gst = order_value_excl_gst,
            workflow_status      = "Draft",
            current_level        = 0,
            locked               = False,
            created_by           = user_id,
        )

        db.session.add(budget)
        _write_budget_lines(budget, data)

        db.session.commit()

        return res("Budget created", {
            "id":         budget.id,
            "budgetNo":   budget.budget_no,
            "budgetUuid": budget.budget_uuid,
        }, 201)

    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 2. LIST
# ══════════════════════════════════════════════════════════════════

def get_budget_list(args):
    try:
        project_code = args.get("projectCode")
        if not project_code:
            return res("projectCode required", [], 400)

        query = BudgetMaster.query.filter(BudgetMaster.project_code == project_code)

        if args.get("workflowStatus"):
            query = query.filter(BudgetMaster.workflow_status == args.get("workflowStatus"))

        if args.get("search"):
            term = f"%{args.get('search')}%"
            query = query.filter(
                db.or_(
                    BudgetMaster.budget_no.ilike(term),
                    BudgetMaster.sale_order_no.ilike(term),
                    BudgetMaster.sale_order_title.ilike(term),
                )
            )

        from sqlalchemy.orm import joinedload
        rows = paginate_query(query.options(joinedload(BudgetMaster.creator)).order_by(BudgetMaster.id.desc()))[0]

        result = [
            {
                "id":               row.id,
                "budgetNo":         row.budget_no,
                "budgetDate":       _fmt_date(row.budget_date),
                "saleOrderNo":      row.sale_order_no,
                "saleOrderTitle":   row.sale_order_title,
                "totalInitialCost": float(row.total_initial_cost or 0),
                "totalCcCost":      float(row.total_cc_cost      or 0),
                "grandTotal":       float(row.grand_total        or 0),
                "workflowStatus":   row.workflow_status,
                "createdBy":        row.creator.username if row.creator else None,
                "createdAt":        _fmt_date(row.created_at),
                "createdTs":        created_ts(row.created_at),
            }
            for row in rows
        ]

        return res("Budget list fetched", result, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 3. DETAILS
# ══════════════════════════════════════════════════════════════════

def _with_lines():
    """Items → CC lines → entries in one query per level (not one per row)."""
    from sqlalchemy.orm import selectinload
    return selectinload(BudgetMaster.items).selectinload(BudgetItem.cc_codes) \
        .selectinload(BudgetItemCCCode.entries)


def get_budget_details(budget_id):
    try:
        budget = BudgetMaster.query.options(_with_lines()).filter(BudgetMaster.id == budget_id).first()
        if not budget:
            return res("Budget not found", [], 404)
        return res("Budget details fetched", _build_detail_payload(budget), 200)
    except Exception as e:
        return res(str(e), [], 500)


def get_budget_by_uuid(budget_uuid):
    try:
        budget = BudgetMaster.query.options(_with_lines()).filter_by(budget_uuid=budget_uuid).first()
        if not budget:
            return res("Budget not found", [], 404)
        return res("Budget details fetched", _build_detail_payload(budget), 200)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 4. EDIT
# ══════════════════════════════════════════════════════════════════

def edit_budget(budget_id, data, user_id):
    try:
        budget = locked(BudgetMaster, budget_id)
        if not budget:
            return res("Budget not found", [], 404)
        if budget.locked:
            return res("Budget is locked and cannot be edited", [], 400)
        if budget.workflow_status not in ("Draft", "Reback"):
            return res("Only Draft or Reback budgets can be edited", [], 400)

        allowed = is_creator(budget.project_code, _MODULE, user_id)
        if not allowed:
            return res("You are not a Budget creator", [], 403)

        items_raw = data.get("items", [])
        if not items_raw:
            return res("At least one item is required", [], 400)

        if data.get("budgetDate"):
            budget.budget_date = _parse_date(data.get("budgetDate"))
        if data.get("remarks") is not None:
            budget.remarks = data.get("remarks") or None
        if data.get("orderValueExclGst") is not None:
            budget.order_value_excl_gst = Decimal(str(data.get("orderValueExclGst") or 0))
        # Rebuild items, CC lines, entries and totals from the request
        _delete_budget_lines(budget)
        _write_budget_lines(budget, data)

        if budget.workflow_status == "Reback":
            budget.correction_sent_at = None

        budget.updated_by = user_id
        budget.updated_at = datetime.utcnow()

        db.session.commit()

        return res("Budget updated", {"id": budget.id, "budgetNo": budget.budget_no}, 200)

    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 5. SUBMIT
# ══════════════════════════════════════════════════════════════════

def submit_budget(budget_id, submitted_by):
    try:
        budget = locked(BudgetMaster, budget_id)
        if not budget:
            return res("Budget not found", [], 404)
        if budget.workflow_status not in ("Draft", "Reback"):
            return res("Budget already submitted", [], 400)
        if not budget.items:
            return res("Budget has no items", [], 400)

        if budget.workflow_status == "Reback":
            budget.current_level = 0

        first_level = get_first_approver(budget.project_code, _MODULE)

        if not first_level:
            budget.workflow_status   = "Approved"
            budget.locked            = True
            budget.approved_by       = submitted_by
            budget.submitted_at      = datetime.utcnow()
            budget.final_approved_at = datetime.utcnow()
        else:
            budget.workflow_status = f"Pending_L{first_level.level_no}"
            budget.current_level   = first_level.level_no
            budget.locked          = True
            budget.submitted_at    = datetime.utcnow()

        create_history(
            project_code=budget.project_code,
            module_code=_MODULE,
            record_id=budget.id,
            level_no=budget.current_level,
            action="SUBMIT",
            action_by=submitted_by,
        )

        budget.submitted_by = submitted_by
        budget.updated_by   = submitted_by
        budget.updated_at   = datetime.utcnow()

        db.session.commit()

        try:
            submitter = User.query.get(submitted_by)
            submitter_name = submitter.username if submitter else str(submitted_by)
            if first_level:
                wa.on_submit(
                    module_code="budget",
                    doc_no=budget.budget_no,
                    uuid=str(budget.budget_uuid),
                    project_code=budget.project_code,
                    submitter_name=submitter_name,
                    approver_user=first_level.user,
                    current_level=first_level.level_no,
                    record_id=budget.id,
                )
        except Exception:
            pass

        return res("Budget submitted", {
            "id":             budget.id,
            "budgetNo":       budget.budget_no,
            "workflowStatus": budget.workflow_status,
        }, 200)

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 6. APPROVE
# ══════════════════════════════════════════════════════════════════

def approve_budget(budget_id, approved_by, comments=None):
    try:
        budget = locked(BudgetMaster, budget_id)
        if not budget:
            return res("Budget not found", [], 404)
        if not budget.workflow_status.startswith("Pending"):
            return res("Budget is not pending approval", [], 400)

        allowed = is_current_approver(
            budget.project_code, _MODULE, budget.current_level, approved_by
        )
        if not allowed:
            return res("You are not the current approver", [], 403)

        gap = get_gap_level(budget.project_code, _MODULE, budget.current_level)
        if gap:
            return res(f"L{gap} is not assigned. Please assign before approving.", [], 400)

        next_level = get_next_approver(budget.project_code, _MODULE, budget.current_level)

        if next_level:
            create_history(
                project_code=budget.project_code, module_code=_MODULE,
                record_id=budget.id, level_no=budget.current_level,
                action="APPROVE", action_by=approved_by, comments=comments,
            )
            budget.current_level   = next_level.level_no
            budget.workflow_status = f"Pending_L{next_level.level_no}"
        else:
            create_history(
                project_code=budget.project_code, module_code=_MODULE,
                record_id=budget.id, level_no=budget.current_level,
                action="FINAL_APPROVE", action_by=approved_by, comments=comments,
            )
            budget.workflow_status   = "Approved"
            budget.locked            = True
            budget.approved_by       = approved_by
            budget.final_approved_at = datetime.utcnow()

        budget.updated_by = approved_by
        budget.updated_at = datetime.utcnow()

        db.session.commit()

        try:
            approver_user = User.query.get(approved_by)
            approver_name = approver_user.username if approver_user else str(approved_by)
            if next_level:
                wa.on_approve(
                    module_code="budget",
                    doc_no=budget.budget_no,
                    uuid=str(budget.budget_uuid),
                    project_code=budget.project_code,
                    approver_name=approver_name,
                    prev_level=budget.current_level,
                    next_approver_user=next_level.user,
                    next_level=next_level.level_no,
                    record_id=budget.id,
                )
            else:
                creator_user = User.query.get(budget.created_by)
                wa.on_final_approve(
                    module_code="budget",
                    doc_no=budget.budget_no,
                    uuid=str(budget.budget_uuid),
                    project_code=budget.project_code,
                    approver_name=approver_name,
                    creator_user=creator_user,
                    record_id=budget.id,
                )
        except Exception:
            pass

        return res("Budget approved", {
            "id":             budget.id,
            "workflowStatus": budget.workflow_status,
            "currentLevel":   budget.current_level,
        }, 200)

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 7. REBACK
# ══════════════════════════════════════════════════════════════════

def reback_budget(budget_id, reback_by, comments=None):
    try:
        budget = locked(BudgetMaster, budget_id)
        if not budget:
            return res("Budget not found", [], 404)
        if not budget.workflow_status.startswith("Pending"):
            return res("Budget is not pending", [], 400)
        if not comments:
            return res("Comments required for reback", [], 400)

        allowed = is_current_approver(
            budget.project_code, _MODULE, budget.current_level, reback_by
        )
        if not allowed:
            return res("You are not the current approver", [], 403)

        budget.workflow_status    = "Reback"
        budget.locked             = False
        budget.correction_sent_at = datetime.utcnow()
        budget.updated_by         = reback_by
        budget.updated_at         = datetime.utcnow()

        create_history(
            project_code=budget.project_code, module_code=_MODULE,
            record_id=budget.id, level_no=budget.current_level,
            action="REBACK", action_by=reback_by, comments=comments,
        )

        db.session.commit()

        try:
            reback_user = User.query.get(reback_by)
            reback_name = reback_user.username if reback_user else str(reback_by)
            creator_user = User.query.get(budget.created_by)
            wa.on_reback(
                module_code="budget",
                doc_no=budget.budget_no,
                uuid=str(budget.budget_uuid),
                project_code=budget.project_code,
                approver_name=reback_name,
                creator_user=creator_user,
                comments=comments,
                record_id=budget.id,
            )
        except Exception:
            pass

        return res("Budget sent for correction", {
            "id":             budget.id,
            "workflowStatus": budget.workflow_status,
        }, 200)

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 8. REJECT
# ══════════════════════════════════════════════════════════════════

def reject_budget(budget_id, rejected_by, comments=None):
    try:
        budget = locked(BudgetMaster, budget_id)
        if not budget:
            return res("Budget not found", [], 404)
        if not budget.workflow_status.startswith("Pending"):
            return res("Budget is not pending", [], 400)
        if not comments:
            return res("Comments required for rejection", [], 400)

        allowed = is_current_approver(
            budget.project_code, _MODULE, budget.current_level, rejected_by
        )
        if not allowed:
            return res("You are not the current approver", [], 403)

        budget.workflow_status = "Rejected"
        budget.locked          = True
        budget.rejected_at     = datetime.utcnow()
        budget.rejected_by     = rejected_by
        budget.status          = "Inactive"
        budget.updated_by      = rejected_by
        budget.updated_at      = datetime.utcnow()

        create_history(
            project_code=budget.project_code, module_code=_MODULE,
            record_id=budget.id, level_no=budget.current_level,
            action="REJECT", action_by=rejected_by, comments=comments,
        )

        db.session.commit()

        try:
            rejected_user = User.query.get(rejected_by)
            rejected_name = rejected_user.username if rejected_user else str(rejected_by)
            creator_user = User.query.get(budget.created_by)
            wa.on_reject(
                module_code="budget",
                doc_no=budget.budget_no,
                uuid=str(budget.budget_uuid),
                project_code=budget.project_code,
                approver_name=rejected_name,
                creator_user=creator_user,
                comments=comments,
                record_id=budget.id,
            )
        except Exception:
            pass

        return res("Budget rejected", {
            "id":             budget.id,
            "workflowStatus": budget.workflow_status,
        }, 200)

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 9. HISTORY
# ══════════════════════════════════════════════════════════════════

def get_budget_history(budget_id):
    try:
        budget = BudgetMaster.query.get(budget_id)
        if not budget:
            return res("Budget not found", [], 404)

        rows = get_history(_MODULE, budget.id)

        history = [
            {
                "id":        row.id,
                "action":    row.action,
                "level":     row.level_no,
                "comments":  row.comments,
                "actionBy":  row.user.username if row.user else None,
                "createdAt": (
                    row.created_at.strftime("%Y-%m-%d %H:%M:%S")
                    if row.created_at else None
                ),
            }
            for row in rows
        ]

        steps = get_approval_steps(budget.project_code, _MODULE, budget, rows)

        return res("History fetched", {
            "workflowStatus": budget.workflow_status,
            "currentLevel":   budget.current_level,
            "approvalSteps":  steps,
            "history":        history,
        }, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 10. MY APPROVAL STATUS
# ══════════════════════════════════════════════════════════════════

def get_budget_my_approval_status(budget_id, user_id):
    try:
        budget = BudgetMaster.query.get(budget_id)
        if not budget:
            return res("Budget not found", [], 404)
        data = get_my_approval_status(budget.project_code, _MODULE, budget, user_id)
        return res("Approval status", data, 200)
    except Exception as e:
        return res(str(e), [], 500)

# app/modules/suggestions/common.py
"""
Shared pieces for the historical-suggestion providers.

Every provider answers one question ("what did we pay for this item before?",
"what was received on this PO line so far?") with a small, fixed-shape result
the frontend renders with one component:

    {
      "context":  "item_purchase",
      "title":    "Purchase rate history",
      "subject":  {"code": "...", "name": "...", "unit": "..."},
      "stats":    [{"key", "label", "value", "kind"}],     kind: money | qty | count | text | percent
      "sections": [{"key", "title", "columns": [...], "rows": [...]}],
      "links":    {"item360": id, "vendor360": id, "itemTrace": id},
    }

Access: rows only come from projects where the user holds VIEW / EDIT /
APPROVER on the page that guards that document type (TraceAccess, the same
rule as the Traceability Workbench and the 360 view). Projects the user can't
see are left out completely — no counts, no masked rows.

History = final-approved documents only (workflow_status == "Approved") that
are not inactive / cancelled. The document being edited is always excluded.
"""

from decimal import Decimal

from sqlalchemy import or_, false

APPROVED = "Approved"
DEAD_STATUSES = ("Inactive", "Cancelled", "Deleted")

DEFAULT_LIMIT = 10
MAX_LIMIT = 50


class Params:
    """Query-string parameters, parsed once."""

    def __init__(self, args):
        self.args = args
        self.item_code = (args.get("itemCode") or "").strip() or None
        self.item_name = (args.get("itemName") or "").strip() or None
        self.project_code = (args.get("projectCode") or "").strip() or None
        self.scope = "project" if args.get("scope") == "project" else "all"
        self.vendor_only = args.get("vendorOnly") in ("1", "true", "True")
        self.vendor_id = self.int("vendorId")
        self.exclude_id = self.int("excludeId")
        try:
            limit = int(args.get("limit") or DEFAULT_LIMIT)
        except (TypeError, ValueError):
            limit = DEFAULT_LIMIT
        self.limit = max(1, min(limit, MAX_LIMIT))

    def int(self, name):
        try:
            v = self.args.get(name)
            return int(v) if v not in (None, "", "null", "undefined") else None
        except (TypeError, ValueError):
            return None

    def str(self, name):
        v = (self.args.get(name) or "").strip()
        return v or None


def alive(model):
    """Approved and not inactive / cancelled."""
    cond = [model.workflow_status == APPROVED]
    if hasattr(model, "status"):
        cond.append(or_(model.status.is_(None), model.status.notin_(DEAD_STATUSES)))
    return cond


def project_condition(col, access, pages, params, project_code=None):
    """
    SQL condition limiting `col` to the projects the user may see for `pages`
    (and to the current project when scope == "project").
    Returns sqlalchemy false() when nothing is allowed, so the query returns
    no rows without a special case in every provider.
    """
    allowed = access.projects_for_pages(pages)          # None = every project
    project_code = project_code or params.project_code
    if params.scope == "project":
        if not project_code:
            return false()
        if allowed is not None and project_code not in allowed:
            return false()
        return col == project_code
    if allowed is None:
        return None
    if not allowed:
        return false()
    return col.in_(allowed)


def apply(query, *conditions):
    for c in conditions:
        if c is not None:
            query = query.filter(c)
    return query


def num(v):
    if v is None:
        return None
    if isinstance(v, Decimal):
        return float(v)
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def day(v):
    if v is None:
        return None
    try:
        return v.strftime("%Y-%m-%d")
    except AttributeError:
        return str(v)[:10]


def col(key, label, kind="text", align=None):
    c = {"key": key, "label": label, "kind": kind}
    if align:
        c["align"] = align
    return c


def stat(key, label, value, kind="money"):
    return {"key": key, "label": label, "value": value, "kind": kind}


def section(key, title, columns, rows, empty=None):
    return {"key": key, "title": title, "columns": columns, "rows": rows,
            "empty": empty or "No approved history found in your projects."}


def rate_stats(agg_row, last_rate, vendor_last=None, count_label="Records"):
    """min / max / avg / last from an aggregate row (count, min, max, avg)."""
    count, mn, mx, avg = agg_row if agg_row else (0, None, None, None)
    out = [
        stat("last", "Last rate", num(last_rate)),
        stat("avg", "Average", round(num(avg), 2) if avg is not None else None),
        stat("min", "Lowest", num(mn)),
        stat("max", "Highest", num(mx)),
        stat("count", count_label, int(count or 0), "count"),
    ]
    if vendor_last is not None:
        out.insert(1, stat("vendorLast", "Last from this vendor", num(vendor_last)))
    return out

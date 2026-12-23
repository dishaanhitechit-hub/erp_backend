"""
My approvals across every project I can open — for the user dashboard (/dashboard).

  pending   records waiting on MY approval now (my APPROVER level in that project's path)
  done      my approval actions (approve / final approve / reject / reback) from approval_history
  waiting   records I created that are still waiting on someone else's approval

Every approvable document type comes from the reback registry (unapprove.UNAPPROVE_MODULES):
its table, approval-history code and project. Nothing here changes data.
"""

import re
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.extensions import db
from app.alias_helper import get_approval_module
from app.models.approval_path import ApprovalHistory, ApprovalPath

APP_TZ = ZoneInfo("Asia/Kolkata")

# approval_history.action values, old and new spellings
ACTIONS = {
    "APPROVE": "approved", "FINAL_APPROVE": "approved", "Approved": "approved",
    "REJECT": "rejected", "Rejected": "rejected",
    "REBACK": "reback", "Reback": "reback",
}
_LEVEL = re.compile(r"^Pending_L(\d+)$")
AGING = (("0–1 day", 1), ("1–3 days", 3), ("3–7 days", 7), ("Over 7 days", None))
MAX_ITEMS = 150

# history codes that only callable registry entries produce
_EXTRA_LABELS = {
    "billing_by_grn": "Billing by GRN", "billing_by_srn": "Billing by SRN",
    "payment_request": "Payment Request", "payment_request_journal": "Payment Request (Journal)",
    "sale_claim_bill": "Claim Bill", "sale_certified_bill": "Certified Bill",
    "sale_order_amendment": "Sale Order Amendment",
}


def _registry():
    from app.modules.workflow.unapprove import UNAPPROVE_MODULES, _load, _labels
    labels = _labels()
    out = []
    for key, spec in UNAPPROVE_MODULES.items():
        try:
            model = _load(spec["model"])
        except Exception:                       # a module that is not installed here
            continue
        cols = model.__table__.c
        if "workflow_status" not in cols:
            continue
        doc = spec.get("doc") or next((c.name for c in model.__table__.columns if c.name.endswith("_no")), None)
        out.append({
            "key": key, "model": model, "doc": doc, "history": spec.get("history"),
            "project": spec.get("project"),
            "label": labels.get(key) or key.replace("_", " ").title(),
        })
    return out


def _history_labels(reg):
    """approval-history code -> label. A code shared by several document types (petty_cash is
    docket + journal voucher + budget) can't be told apart in history, so it gets its group name."""
    from app.models.approval_path import ModuleMaster
    by_code = defaultdict(list)
    for r in reg:
        if isinstance(r["history"], str):
            by_code[r["history"]].append(r["label"])
    names = {m.module_code: m.module_name for m in ModuleMaster.query.all()}
    lab = dict(_EXTRA_LABELS)
    for code, labels in by_code.items():
        lab[code] = labels[0] if len(labels) == 1 else (names.get(code) or code.replace("_", " ").title())
    return lab


def _my_projects(user_id, role):
    from app.models.project import Project
    from app.models.project_role import ProjectUserRole
    q = Project.query
    if role not in ("admin", "super_admin"):
        q = q.join(ProjectUserRole, Project.id == ProjectUserRole.project_id).filter(ProjectUserRole.user_id == user_id).distinct()
    return {p.project_code: p.project_name for p in q.all()}


def _project_of(entry, rec):
    fn = entry["project"]
    try:
        return fn(rec) if fn else rec.project_code
    except Exception:
        return None


def _history_code(entry, rec):
    h = entry["history"]
    try:
        return h(rec) if callable(h) else h
    except Exception:
        return None


def _iso(dt):
    return dt.isoformat() + "Z" if dt else None


def summary(user_id, role=None):
    reg = _registry()
    hist_label = _history_labels(reg)
    projects = _my_projects(user_id, role)
    codes = set(projects)
    now = datetime.utcnow()

    # my approver levels: (project, approval module) -> {levels}
    my_levels = defaultdict(set)
    for p in ApprovalPath.query.filter_by(user_id=user_id, path_type="APPROVER").all():
        if p.project_code in codes:
            my_levels[(p.project_code, p.module_code)].add(p.level_no)
    approval_code = {}

    def approval_of(hcode):
        if hcode not in approval_code:
            approval_code[hcode] = get_approval_module(hcode)
        return approval_code[hcode]

    per_project = {c: {"projectCode": c, "projectName": n, "pending": 0, "done": 0, "doneMonth": 0, "waiting": 0}
                   for c, n in projects.items()}
    per_module = defaultdict(lambda: {"pending": 0, "done": 0, "doneMonth": 0, "waiting": 0})
    pending_items, waiting_items = [], []
    aging = [0] * len(AGING)

    def group(hcode, entry):
        return hist_label.get(hcode) or entry["label"]

    def item(entry, rec, pcode, hcode, level):
        created = getattr(rec, "created_at", None)
        return {
            "key": entry["key"], "module": hcode, "label": entry["label"], "id": rec.id,
            "docNo": (getattr(rec, entry["doc"], None) if entry["doc"] else None) or f"#{rec.id}",
            "projectCode": pcode, "projectName": projects.get(pcode),
            "level": level, "createdTs": _iso(created),
            "ageDays": round((now - created).total_seconds() / 86400, 1) if created else None,
        }

    for entry in reg:
        M = entry["model"]
        q = M.query.filter(M.workflow_status.like("Pending_L%"))
        if entry["project"] is None:
            q = q.filter(M.project_code.in_(codes or {""}))
        for rec in q.all():
            pcode = _project_of(entry, rec)
            if pcode not in codes:
                continue
            m = _LEVEL.match(rec.workflow_status or "")
            level = int(m.group(1)) if m else None
            hcode = _history_code(entry, rec) or entry["key"]
            mine_to_approve = level is not None and level in my_levels.get((pcode, approval_of(hcode)), ())
            if mine_to_approve:
                it = item(entry, rec, pcode, hcode, level)
                pending_items.append(it)
                per_project[pcode]["pending"] += 1
                per_module[group(hcode, entry)]["pending"] += 1
                age = it["ageDays"] or 0
                for i, (_, upto) in enumerate(AGING):
                    if upto is None or age < upto:
                        aging[i] += 1
                        break
            elif rec.created_by == user_id:
                waiting_items.append(item(entry, rec, pcode, hcode, level))
                per_project[pcode]["waiting"] += 1
                per_module[group(hcode, entry)]["waiting"] += 1

    # my approval actions
    local_now = datetime.now(APP_TZ)
    month_start = local_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0) \
        .astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
    trend_from_local = (local_now - timedelta(days=29)).date()
    trend = {(trend_from_local + timedelta(days=i)).isoformat(): {"approved": 0, "rejected": 0, "reback": 0}
             for i in range(30)}
    done = {"approved": 0, "rejected": 0, "reback": 0}
    done_month = {"approved": 0, "rejected": 0, "reback": 0}
    recent = []

    rows = (
        db.session.query(ApprovalHistory)
        .filter(ApprovalHistory.action_by == user_id, ApprovalHistory.action.in_(tuple(ACTIONS)),
                ApprovalHistory.project_code.in_(codes or {""}))
        .order_by(ApprovalHistory.id.desc())
        .all()
    )
    for h in rows:
        kind = ACTIONS[h.action]
        label = hist_label.get(h.module_code) or (h.module_code or "").replace("_", " ").title()
        done[kind] += 1
        per_module[label]["done"] += 1
        if h.project_code in per_project:
            per_project[h.project_code]["done"] += 1
        ts = h.created_at
        if ts and ts >= month_start:
            done_month[kind] += 1
            per_module[label]["doneMonth"] += 1
            if h.project_code in per_project:
                per_project[h.project_code]["doneMonth"] += 1
        if ts:
            day = ts.replace(tzinfo=ZoneInfo("UTC")).astimezone(APP_TZ).date().isoformat()
            if day in trend:
                trend[day][kind] += 1
        if len(recent) < 12:
            recent.append({"action": kind, "module": h.module_code, "label": label, "recordId": h.record_id,
                           "projectCode": h.project_code, "projectName": projects.get(h.project_code),
                           "level": h.level_no, "comments": h.comments, "createdTs": _iso(ts)})

    pending_items.sort(key=lambda x: -(x["ageDays"] or 0))
    waiting_items.sort(key=lambda x: -(x["ageDays"] or 0))
    proj_rows = sorted(per_project.values(), key=lambda r: (-r["pending"], -r["doneMonth"], r["projectCode"]))
    mod_rows = sorted(({"label": k, **v} for k, v in per_module.items()),
                      key=lambda r: (-r["pending"], -r["doneMonth"], -r["done"], r["label"]))
    ages = [i["ageDays"] for i in pending_items if i["ageDays"] is not None]

    return {
        "totals": {
            "pending": len(pending_items),
            "waiting": len(waiting_items),
            "doneMonth": sum(done_month.values()),
            "doneAll": sum(done.values()),
            "month": done_month,
            "all": done,
            "oldestPendingDays": max(ages) if ages else None,
            "approverProjects": len({p for (p, _) in my_levels}),
        },
        "projects": proj_rows,
        "modules": mod_rows,
        "aging": [{"label": l, "count": aging[i]} for i, (l, _) in enumerate(AGING)],
        "trend": [{"date": d, **v} for d, v in trend.items()],
        "pendingItems": pending_items[:MAX_ITEMS],
        "waitingItems": waiting_items[:MAX_ITEMS],
        "recent": recent,
        "generatedTs": _iso(now),
    }

"""Asset overdue alerts — P4, ASSET_MANAGEMENT_PLAN.md §11 "P4 design" Q4.

collect(project)  the alert items (dashboard shows them; the job sends them)
run_daily()       one digest per person per day: in-app always, WhatsApp only
                  while app_setting "asset_alerts_whatsapp" = {"enabled": true}

Who gets an item: users with EDIT on the item's page in that project, plus the
employee custodian (their own login) for their own overdue custody slip.
"""
import logging
import os
from collections import defaultdict
from datetime import date

from app.extensions import db
from app.models.issueTracker import AppSetting

from .common import iso

log = logging.getLogger(__name__)

WA_SETTING = "asset_alerts_whatsapp"
SERVICE_DUE_DAYS = 3
RECEIPT_WAIT_DAYS = 2
PAGES = {  # kind → (page whose EDIT holders hear about it, frontend path)
    "LOAN_LENT": ("am_asset_receipt", "/asset-management/loans"),
    "LOAN_BORROWED": ("am_asset_receipt", "/asset-management/loans"),
    "CUSTODY": ("am_daily_issue_return", "/asset-management/daily-issue-return"),
    "SERVICE_DUE": ("am_maintenance_repair", "/asset-management/maintenance-repair"),
    "RECEIPT_WAITING": ("am_asset_receipt", "/asset-management/asset-receipts"),
}


def whatsapp_enabled():
    row = AppSetting.query.get(WA_SETTING)
    return bool(row and isinstance(row.value, dict) and row.value.get("enabled"))


def collect(project=None, today=None):
    """[{kind, projectCode, docNo, id, text, due, daysOverdue, link, employeeId?}]"""
    from .loans import pending_receipt_items
    from .reports import outstanding_rows, service_due
    today = today or date.today()
    items = []
    for r in outstanding_rows(project, today):
        if not r["daysOverdue"]:
            continue
        q = r.get("qtyText") or f"{r['qty']:g}"
        if r["kind"] == "CUSTODY":
            text = f"{r['docNo']}: {q} × {r['assets']} with {r['counterparty']}, due {r['due']}"
        elif r["kind"] == "LOAN_LENT":
            text = f"{r['docNo']}: {q} × {r['assets']} lent to {r['counterparty']}, due back {r['due']}"
        else:
            text = f"{r['docNo']}: {q} × {r['assets']} borrowed from {r['counterparty']}, return due {r['due']}"
        items.append({"kind": r["kind"], "projectCode": r["projectCode"], "id": r["id"], "docNo": r["docNo"],
                      "due": r["due"], "daysOverdue": r["daysOverdue"], "employeeId": r.get("employeeId"),
                      "text": f"{text} ({r['daysOverdue']} days overdue)",
                      "link": f"{PAGES[r['kind']][1]}/{r['id']}"})
    for m in service_due(project, within_days=SERVICE_DUE_DAYS, today=today):
        what = (m.unit.unit_tag if m.unit else None) or f"{m.qty:g} × {m.asset_code}"
        items.append({"kind": "SERVICE_DUE", "projectCode": m.project_code, "id": m.id, "docNo": m.maint_no,
                      "due": iso(m.next_service_due),
                      "daysOverdue": max((today - m.next_service_due).days, 0),
                      "text": f"{what}: service due {iso(m.next_service_due)} (last {m.maint_no})",
                      "link": f"{PAGES['SERVICE_DUE'][1]}/{m.id}"})
    projects = [project] if project else _projects_with_incoming()
    for p in projects:
        for r in pending_receipt_items(p):
            sent = date.fromisoformat(r["date"]) if r.get("date") else today
            waited = (today - sent).days
            if waited <= RECEIPT_WAIT_DAYS:
                continue
            what = "Loan" if r["kind"] == "LOAN_IN" else "Return"
            items.append({"kind": "RECEIPT_WAITING", "projectCode": p, "id": r["loanId"],
                          "docNo": r["docNo"] or r["loanNo"], "due": r["date"], "daysOverdue": waited,
                          "text": f"{what} {r['docNo'] or r['loanNo']} from {r['fromProject']} "
                                  f"not confirmed for {waited} days",
                          "link": PAGES["RECEIPT_WAITING"][1]})
    items.sort(key=lambda x: (-x["daysOverdue"], x["kind"], x["docNo"] or ""))
    return items


def _projects_with_incoming():
    from app.models.assetMgmt import AssetLoan, AssetLoanReturn
    ps = {p for (p,) in db.session.query(AssetLoan.borrower_project_code)
          .filter(AssetLoan.status == "IN_TRANSIT").distinct()}
    ps |= {p for (p,) in db.session.query(AssetLoanReturn.lender_project_code)
           .filter(AssetLoanReturn.workflow_status == "Approved").distinct()}
    return sorted(ps)


def _editors(project_code, page, cache):
    """User ids with <page>.EDIT in the project (cached per run)."""
    key = (project_code, page)
    if key in cache:
        return cache[key]
    from app.models.project import Project
    from app.models.project_role import ProjectUserRole
    from app.models.user import User
    from app.modules.setting.permission_service import get_user_permissions
    proj = Project.query.filter_by(project_code=project_code).first()
    users = set()
    if proj:
        uids = {u for (u,) in db.session.query(ProjectUserRole.user_id).filter_by(project_id=proj.id).distinct()}
        active = {u.id for u in User.query.filter(User.id.in_(uids)).all()
                  if getattr(u, "is_active", True) is not False} if uids else set()
        users = {u for u in active if get_user_permissions(proj.id, u).get(f"{page}.EDIT")}
    cache[key] = users
    return users


def recipients(items):
    """user_id → [items]"""
    from app.models.employee import Employee
    cache, out = {}, defaultdict(list)
    emp_user = {}
    for it in items:
        uids = set(_editors(it["projectCode"], PAGES[it["kind"]][0], cache))
        eid = it.get("employeeId")
        if eid:
            if eid not in emp_user:
                e = Employee.query.get(eid)
                emp_user[eid] = e.user_id if e else None
            if emp_user[eid]:
                uids.add(emp_user[eid])
        for u in uids:
            out[u].append(it)
    return out


def run_daily(today=None, send_whatsapp=None):
    """Returns {"items": n, "users": n, "whatsapp": n}. Safe to call twice: the
    scheduler wraps it in a once-per-day guard."""
    from app.models.user import User
    today = today or date.today()
    items = collect(None, today)
    by_user = recipients(items)
    wa = whatsapp_enabled() if send_whatsapp is None else send_whatsapp
    sent_wa = 0
    for uid, its in by_user.items():
        title = f"Assets: {len(its)} item(s) need attention"
        lines = [f"• [{i['projectCode']}] {i['text']}" for i in its[:15]]
        if len(its) > 15:
            lines.append(f"… and {len(its) - 15} more")
        body = "\n".join(lines)
        try:
            from app.modules.communication.chatting.notification_service import push_notification
            push_notification(uid, "asset_alert", title, body,
                              {"link": "/asset-management/dashboard", "count": len(its), "date": iso(today)})
        except Exception:
            db.session.rollback()
            log.warning("asset alert in-app notification failed for user %s", uid, exc_info=True)
        if not wa:
            continue
        u = User.query.get(uid)
        phone = u and (getattr(u, "wp_mobile", None) or getattr(u, "mobile", None))
        if not phone:
            continue
        try:
            from app.modules.communication.whatsapp_service import send_template
            base = (os.getenv("FRONTEND_BASE_URL") or "").rstrip("/")
            send_template(
                phone=phone, template_name=os.getenv("ASSET_ALERT_WA_TEMPLATE", "erp_ping_alert"),
                body_params={"sender_name": "ERP Assets", "ping_type": title,
                             "details": body.replace("\n", " ")[:900],
                             "erp_link": f"{base}/asset-management/dashboard"},
                module_code="asset_management", record_id=uid, event=f"ASSET_ALERT_{today.isoformat()}",
            )
            sent_wa += 1
        except Exception:
            log.warning("asset alert WhatsApp failed for user %s", uid, exc_info=True)
    return {"items": len(items), "users": len(by_user), "whatsapp": sent_wa}

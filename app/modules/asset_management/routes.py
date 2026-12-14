"""Asset Management API — mounted at /asset-management (see ASSET_MANAGEMENT_PLAN.md §6).

Writes are checked by app/middleware/project_guard.py (page EDIT in the
project); approve / reject / reback by the project's approval path.
"""
from flask import Blueprint, g, request

from app.extensions import db
from app.middleware.auth_middleware import login_required
from app.models.assetMgmt import AssetBatch
from app.response import res

from . import opening, queries
from .common import AssetError, uid, wrap
from .registration import tag_units

asset_bp = Blueprint("asset_management", __name__)


def _body():
    return request.get_json(silent=True) or {}


def _u():
    return uid(g.current_user.get("id"))


def _comments():
    return _body().get("comments")


# ── register (read) ──────────────────────────────────────────────────────────
@asset_bp.get("/register")
@login_required
@wrap
def register():
    return queries.register(request.args)


@asset_bp.get("/batches")
@login_required
@wrap
def batch_list():
    return queries.batches(request.args)


@asset_bp.get("/batches/<int:batch_id>")
@login_required
@wrap
def batch_get(batch_id):
    return queries.batch_detail(batch_id)


@asset_bp.get("/units")
@login_required
@wrap
def unit_list():
    return queries.units(request.args)


@asset_bp.get("/units/<int:unit_id>")
@login_required
@wrap
def unit_get(unit_id):
    return queries.unit_detail(unit_id)


@asset_bp.get("/ledger")
@login_required
@wrap
def ledger():
    return queries.ledger(request.args)


# ── tag units (page am_tag_units) ─────────────────────────────────────────────
@asset_bp.post("/batches/<int:batch_id>/tag-units")
@login_required
@wrap
def batch_tag(batch_id):
    batch = AssetBatch.query.get(batch_id)
    if not batch:
        raise AssetError("Batch not found", 404)
    units = tag_units(batch, _body().get("units"), _u())
    db.session.commit()
    return res(f"{len(units)} unit(s) tagged",
               [{"id": u.id, "unitTag": u.unit_tag, "serialNo": u.serial_no} for u in units], 200)


# ── opening registration (page am_opening_registration) ───────────────────────
@asset_bp.get("/opening/list")
@login_required
@wrap
def opening_list():
    return opening.list_(request.args)


@asset_bp.post("/opening/create")
@login_required
@wrap
def opening_create():
    return opening.create(_body(), _u())


@asset_bp.get("/opening/<int:reg_id>")
@login_required
@wrap
def opening_get(reg_id):
    return opening.get(reg_id)


@asset_bp.get("/opening/uuid/<reg_uuid>")
@login_required
@wrap
def opening_get_uuid(reg_uuid):
    return opening.get_by_uuid(reg_uuid)


@asset_bp.put("/opening/edit/<int:reg_id>")
@login_required
@wrap
def opening_edit(reg_id):
    return opening.edit(reg_id, _body(), _u())


@asset_bp.delete("/opening/delete/<int:reg_id>")
@login_required
@wrap
def opening_delete(reg_id):
    return opening.delete(reg_id, _u())


@asset_bp.post("/opening/submit/<int:reg_id>")
@login_required
@wrap
def opening_submit(reg_id):
    return opening.submit(reg_id, _u())


@asset_bp.post("/opening/approve/<int:reg_id>")
@login_required
@wrap
def opening_approve(reg_id):
    return opening.approve(reg_id, _u(), _comments())


@asset_bp.post("/opening/reback/<int:reg_id>")
@login_required
@wrap
def opening_reback(reg_id):
    return opening.reback(reg_id, _u(), _comments())


@asset_bp.post("/opening/reject/<int:reg_id>")
@login_required
@wrap
def opening_reject(reg_id):
    return opening.reject(reg_id, _u(), _comments())


@asset_bp.get("/opening/history/<int:reg_id>")
@login_required
@wrap
def opening_history(reg_id):
    return opening.history(reg_id)


@asset_bp.get("/opening/my-approval-status/<int:reg_id>")
@login_required
@wrap
def opening_my_status(reg_id):
    return opening.my_status(reg_id, _u())


# ── loans, receipts (page am_asset_receipt) ────────────────────────────────────
from . import incidents, loan_queries, loans, returns  # noqa: E402


@asset_bp.get("/available")
@login_required
@wrap
def available():
    return loan_queries.available(request.args)


@asset_bp.get("/loans")
@login_required
@wrap
def loan_list():
    return loan_queries.loans(request.args)


@asset_bp.get("/loans/<int:loan_id>")
@login_required
@wrap
def loan_get(loan_id):
    return loan_queries.loan_detail(loan_id)


@asset_bp.get("/loans/<int:loan_id>/ledger")
@login_required
@wrap
def loan_ledger(loan_id):
    return loan_queries.loan_ledger(loan_id)


@asset_bp.post("/loans/<int:loan_id>/resolve-dispute")
@login_required
@wrap
def loan_resolve(loan_id):
    return loans.resolve_dispute(loan_id, _body(), _u())


@asset_bp.get("/loan-statement")
@login_required
@wrap
def loan_statement():
    return loan_queries.statement(request.args)


@asset_bp.get("/receipts/pending")
@login_required
@wrap
def receipts_pending():
    return loans.pending_receipts(request.args)


@asset_bp.post("/receipts")
@login_required
@wrap
def receipts_confirm():
    return loans.confirm_receipt(_body(), _u())


@asset_bp.post("/receipts/<int:receipt_id>/reverse")
@login_required
@wrap
def receipts_reverse(receipt_id):
    return loans.reverse_receipt(receipt_id, _body(), _u())


# ── Loan Return (am_loan_return) and Loan Incident (am_loan_incident) ─────────
def _doc_routes(prefix, mod, model, name):
    def load(doc_id):
        doc = model.query.filter_by(id=doc_id).populate_existing().with_for_update().first()
        if not doc:
            raise AssetError(f"{name} not found", 404)
        return doc

    views = {
        ("GET", "/list"): lambda: mod.list_(request.args),
        ("POST", "/create"): lambda: mod.create(_body(), _u()),
        ("GET", "/<int:doc_id>"): lambda doc_id: mod.get(doc_id),
        ("GET", "/uuid/<doc_uuid>"): lambda doc_uuid: mod.get_by_uuid(doc_uuid),
        ("PUT", "/edit/<int:doc_id>"): lambda doc_id: mod.edit(doc_id, _body(), _u()),
        ("DELETE", "/delete/<int:doc_id>"): lambda doc_id: mod.delete(doc_id, _u()),
        ("POST", "/submit/<int:doc_id>"): lambda doc_id: mod.flow.submit(load(doc_id), _u()),
        ("POST", "/approve/<int:doc_id>"): lambda doc_id: mod.flow.approve(load(doc_id), _u(), _comments()),
        ("POST", "/reback/<int:doc_id>"): lambda doc_id: mod.flow.reback(load(doc_id), _u(), _comments()),
        ("POST", "/reject/<int:doc_id>"): lambda doc_id: mod.flow.reject(
            load(doc_id), _u(), _comments(), on_reject=getattr(mod, "_on_reject", None)),
        ("GET", "/history/<int:doc_id>"): lambda doc_id: mod.flow.history(load(doc_id)),
        ("GET", "/my-approval-status/<int:doc_id>"): lambda doc_id: mod.flow.my_status(load(doc_id), _u()),
    }
    for (method, path), fn in views.items():
        endpoint = f"{prefix.strip('/').replace('-', '_')}_{method}_{path}".replace("/", "_") \
            .replace("<", "").replace(">", "").replace(":", "_")
        asset_bp.add_url_rule(prefix + path, endpoint=endpoint, view_func=login_required(wrap(fn)),
                              methods=[method])


from app.models.assetMgmt import AssetLoanIncident, AssetLoanReturn  # noqa: E402

_doc_routes("/loan-returns", returns, AssetLoanReturn, "Loan return")
_doc_routes("/loan-incidents", incidents, AssetLoanIncident, "Loan incident")


@asset_bp.get("/loan-returns/suggest")
@login_required
@wrap
def loan_return_suggest():
    return returns.suggest(request.args)


@asset_bp.post("/loan-returns/<int:ret_id>/earmarks")
@login_required
@wrap
def loan_return_earmark(ret_id):
    return returns.release_earmark(ret_id, _body(), _u())


# ── P3: custody, maintenance, disposal ──────────────────────────────────────
from . import custody, disposals, maintenance  # noqa: E402
from app.models.assetMgmt import AssetDisposal  # noqa: E402


@asset_bp.get("/custody")
@login_required
@wrap
def custody_list():
    return custody.list_(request.args)


@asset_bp.get("/custody/custodians")
@login_required
@wrap
def custody_custodians():
    return custody.custodians(request.args)


@asset_bp.post("/custody")
@login_required
@wrap
def custody_create():
    return custody.create(_body(), _u())


@asset_bp.get("/custody/<int:custody_id>")
@login_required
@wrap
def custody_get(custody_id):
    return custody.get(custody_id)


@asset_bp.post("/custody/<int:custody_id>/return")
@login_required
@wrap
def custody_return(custody_id):
    return custody.return_(custody_id, _body(), _u())


@asset_bp.post("/custody/<int:custody_id>/returns/<int:ret_id>/reverse")
@login_required
@wrap
def custody_return_reverse(custody_id, ret_id):
    return custody.reverse_return(custody_id, ret_id, _body(), _u())


@asset_bp.post("/custody/<int:custody_id>/cancel")
@login_required
@wrap
def custody_cancel(custody_id):
    return custody.cancel(custody_id, _body(), _u())


@asset_bp.get("/maintenance")
@login_required
@wrap
def maint_list():
    return maintenance.list_(request.args)


@asset_bp.post("/maintenance")
@login_required
@wrap
def maint_open():
    return maintenance.open_(_body(), _u())


@asset_bp.get("/maintenance/<int:mid>")
@login_required
@wrap
def maint_get(mid):
    return maintenance.get(mid)


@asset_bp.put("/maintenance/<int:mid>")
@login_required
@wrap
def maint_edit(mid):
    return maintenance.edit(mid, _body(), _u())


@asset_bp.post("/maintenance/<int:mid>/close")
@login_required
@wrap
def maint_close(mid):
    return maintenance.close(mid, _body(), _u())


@asset_bp.post("/maintenance/<int:mid>/reopen")
@login_required
@wrap
def maint_reopen(mid):
    return maintenance.reopen(mid, _body(), _u())


@asset_bp.post("/maintenance/<int:mid>/cancel")
@login_required
@wrap
def maint_cancel(mid):
    return maintenance.cancel(mid, _body(), _u())


_doc_routes("/disposals", disposals, AssetDisposal, "Disposal")


@asset_bp.get("/settings")
@login_required
@wrap
def asset_settings():
    return disposals.get_settings()


@asset_bp.put("/settings")
@login_required
@wrap
def asset_settings_save():
    from app.modules.workflow.unapprove import is_admin
    return disposals.save_settings(_body(), _u(), is_admin())


@asset_bp.get("/held")
@login_required
@wrap
def held_list():
    from .held import held_view
    return held_view(request.args)


# ── reports & dashboards (P4) ───────────────────────────────────────────────
def _admin():
    from app.modules.workflow.unapprove import is_admin
    return is_admin()


def _report(fn):
    from . import reports
    return getattr(reports, fn)(request.args, _u(), _admin())


@asset_bp.get("/dashboard")
@login_required
@wrap
def dashboard():
    return _report("project_dashboard")


@asset_bp.get("/org-dashboard")
@login_required
@wrap
def org_dashboard():
    return _report("org_dashboard")


@asset_bp.get("/reports/access")
@login_required
@wrap
def reports_access():
    from .reports import org_allowed
    return res("Report access", {"org": org_allowed(_u(), _admin())}, 200)


@asset_bp.get("/reports/holdings")
@login_required
@wrap
def report_holdings():
    return _report("holdings")


@asset_bp.get("/reports/outstanding")
@login_required
@wrap
def report_outstanding():
    return _report("outstanding")


@asset_bp.get("/reports/maintenance")
@login_required
@wrap
def report_maintenance():
    return _report("maintenance")


@asset_bp.get("/reports/disposals")
@login_required
@wrap
def report_disposals():
    return _report("disposals")


@asset_bp.get("/reports/reconciliation")
@login_required
@wrap
def report_reconciliation():
    return _report("reconciliation")

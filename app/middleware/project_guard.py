"""Project permission guard for write APIs.

Every POST / PUT / PATCH / DELETE under a project-scoped module needs
`<page_code>.EDIT` in the project the record belongs to, as saved in
Settings > Role & Designation (project_designation_permissions merged with
project_user_permissions, via get_user_permissions).

Which project?
  * URL has a record id (edit/submit/delete/...): the project stored on that
    record. The payload cannot fake it.
  * Otherwise (create, bulk import): `projectCode` from the form / JSON body.

Not checked here:
  * GET requests (list / details / lookups) — intentionally left for later.
  * approve / reject / reback — already checked against the project's
    approval path (is_current_approver).
  * super_admin.

"""
import importlib

from flask import request
from flask_jwt_extended import verify_jwt_in_request, get_jwt, get_jwt_identity
from flask_jwt_extended.exceptions import JWTExtendedException
from jwt.exceptions import PyJWTError

from app.response import res

WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

# URL segments whose own approver check already covers project access.
APPROVAL_ACTIONS = {"approve", "reject", "reback"}

# url prefix -> (allowed page codes (EDIT on any one is enough), "module:Model", project attr)
# Longest prefix wins, so sub-paths listed separately override their parent.
RULES = {
    # ---- Resources ----
    "/resource/indent":       (("indent",), "indent_master:IndentMaster", "project_code"),
    "/resource/enquiry":      (("enquiry",), "enquiry_master:EnquiryMaster", "project_code"),
    "/resource/order":        (("order",), "orderMaster:OrderMaster", "project_code"),
    "/resource/pw-order":     (("order",), "ORDER_projectwork:ProjectWorkOrderMaster", "project_code"),
    "/resource/grn":          (("goods_received_note",), "grnMaster:GrnMaster", "project_code"),
    "/resource/gin":          (("goods_issue_note",), "ginMaster:GinMaster", "project_code"),
    "/resource/srn":          (("service_received_note",), "srnMaster:SrnMaster", "project_code"),
    "/resource/bvs":          (("bill_receive_register",), "bvsMaster:BvsMaster", "project_code"),
    "/resource/bss":          (("bill_receive_register",), "bssMaster:BssMaster", "project_code"),
    "/resource/dc":           (("delivery_challan",), "dcMaster:DcMaster", "to_project_code"),
    "/resource/dlr":          (("dlr",), "dlrMaster:DlrMaster", "project_code"),
    # ---- Asset Management ----
    "/asset-management/opening": (("am_opening_registration",), "assetMgmt:AssetOpeningRegistration", "project_code"),
    "/asset-management/batches": (("am_tag_units",), "assetMgmt:AssetBatch", "origin_project_code"),
    "/asset-management/receipts": (("am_asset_receipt",), "assetMgmt:AssetReceipt", "project_code"),
    "/asset-management/loans": (("am_asset_receipt",), "assetMgmt:AssetLoan", "lender_project_code"),
    "/asset-management/loan-returns": (("am_loan_return",), "assetMgmt:AssetLoanReturn", "borrower_project_code"),
    "/asset-management/loan-incidents": (("am_loan_incident",), "assetMgmt:AssetLoanIncident",
                                         "borrower_project_code"),
    "/asset-management/custody": (("am_daily_issue_return",), "assetMgmt:AssetCustody", "project_code"),
    "/asset-management/maintenance": (("am_maintenance_repair",), "assetMgmt:AssetMaintenance", "project_code"),
    "/asset-management/disposals": (("am_depreciation_disposal",), "assetMgmt:AssetDisposal", "project_code"),
    "/resource/stock/closing-stock": (("stock_report",), "closingStock:ClosingStockMaster", "project_code"),
    "/resource/batching":     (("batching_plant",), "batchingPlant:BatchingPlantMaster", "project_code"),
    "/resource/machinery/log-book":  (("log_sheet",), "machineryLogBook:MachineryLogBook", "project_code"),
    "/resource/machinery/log-entry": (("log_sheet",), "machineryLogBook:LogBookEntry", "project_code"),
    # ---- Billing ----
    "/billing/brr":             (("bill_receive_register",), "brrMaster:BrrMaster", "project_code"),
    "/billing/brb":             (("bill_receive_register",), "brbMaster:BrbMaster", "project_code"),
    "/billing/payment-request": (("payment_request", "payment_request_journal"),
                                 "paymentRequest:PaymentRequestMaster", "project_code"),
    # ---- Logistics ----
    "/logistics/transit-request": (("transit_request",), "transitRequest:TransitRequest", "project_code"),
    "/logistics/bill-register":   (("logistics_bill_register",), "logisticsBill:LogisticsBill", "project_code"),
    # ---- Project management ----
    "/project-mgmt/register/drawing-register":   (("drawing_register",), "drawingRegister:DrawingRegister", "project_code"),
    "/project-mgmt/register/bbs-register":       (("bbs_register",), "bbsRegister:BbsRegister", "project_code"),
    "/project-mgmt/register/hindrance-register": (("hindrance_register",), "hindranceRegister:HindranceRegister", "project_code"),
    "/project-mgmt/register/concrete-registry":  (("concrete_register",), "concrete_registry:ConcreteRegistry", "projectcode"),
    "/project-mgmt/billing":              (("sale_claim_bill", "sale_certified_bill"), "billingMaster:BillingMaster", "project_code"),
    "/project-mgmt/og-sale-order":        (("sale_order",), "ogSaleOrder:OgSaleOrderMaster", "project_code"),
    "/project-mgmt/og-sale-order/amendment": (("sale_order",), "ogSaleOrder:OgSaleOrderAmendment", "project_code"),
    "/project-mgmt/uncertain-allocation": (("uncertified_statement",), "uncertainAllocation:UncertainAllocationMaster", "project_code"),
    "/project-mgmt/contract/budget":      (("budget_master",), "budget:BudgetMaster", "project_code"),
    "/project-mgmt/planning/l1":          (("l1_schedule",), "planning:PlanL1Schedule", "project_code"),
    "/project-mgmt/planning/monthly":     (("monthly_planning",), "planning:PlanMonthlyPlan", "project_code"),
    "/project-mgmt/planning/micro":       (("micro_planning",), "planning:PlanMonthlyPlan", "project_code"),
    "/project-mgmt/planning/achievement": (("job_achievement",), "planning:PlanProgressEntry", "project_code"),
    "/project-mgmt/planning/promise":     (("promise_schedule",), "planning:PlanPromiseMilestone", "project_code"),
    # ---- Finance ----
    "/finance/sale-bill":            (("sale",), "saleBill:SaleBillMaster", "project_code"),
    "/finance/cash-flow":            (("cash_flow",), "cashFlow:CashFlowWeek", "scope"),
    "/finance/purchase-bill":        (("purchases",), "purchaseBill:PurchaseBillMaster", "project_code"),
    "/finance/sale-receipt":         (("receipt",), "saleReceipt:SaleReceiptMaster", "project_code"),
    "/finance/sale-receipt-billing": (("receipt",), "saleReceiptBilling:SaleReceiptBillingMaster", "project_code"),
    "/finance/contra-entry":         (("contra",), "contraEntry:ContraEntryMaster", "project_code"),
    "/finance/debit-note":           (("debit_note",), "debitNote:DebitNoteMaster", "project_code"),
    "/finance/credit-note":          (("credit_note",), "creditNote:CreditNoteMaster", "project_code"),
    "/finance/payment-voucher":      (("payment",), "paymentVoucher:PaymentVoucherMaster", "project_code"),
    "/finance/bill-payment":         (("payment",), "billPaymentReceipt:BillPaymentReceiptMaster", "project_code"),
    "/finance/bank-api/payouts/release": (("bank_payout",), "billPaymentReceipt:BillPaymentReceiptMaster", "project_code"),
    "/finance/bank-api/payouts":     (("bank_payout",), "bankPayout:BankPayout", "project_code"),
    "/finance/advance-adjustment":   (("payment",), "advanceAdjustment:AdvanceAdjustmentMaster", "project_code"),
    "/finance/journal-entry":        (("journal",), "journalEntry:JournalEntryMaster", "project_code"),
    "/finance/journal-entry/journal-voucher": (("journal", "petty_cash"), "journalVoucher:PettyCashJournalVoucher", "project_code"),
    "/finance/petty-cash/budget":         (("petty_cash",), "pettyCashBudget:PettyCashBudget", "project_code"),
    "/finance/petty-cash/docket-voucher": (("petty_cash",), "pettyCashDocketVoucher:PettyCashDocketVoucher", "project_code"),
    "/finance/accounting/opening-balance": (("accounting_opening_balance",), "accounting:AccountingLedger", "project_code"),
    # Fund heads are company-level (under a bank / cash account) but are created
    # from the receipt / payment pop-up: EDIT on any of these in the projectCode sent.
    "/finance/fund-head":          (("fund_head", "receipt", "payment"), "fundHead:FundHead", None),
    # a loan is raised by the borrowing project; its approval belongs to the lending one
    "/finance/fund-head/transfer": (("fund_head",), "fundHead:FundHeadTransfer", "request_project_code"),
    "/finance/fund-head/adjustment": (("fund_head",), "fundHead:FundHeadAdjustment", "project_code"),
}

ADMIN_ROLES = {"admin", "super_admin"}

# Records here may have no project (company-level); those need EDIT on the page, or an admin.
NULLABLE_PROJECT = {"/finance/accounting/opening-balance", "/finance/cash-flow"}

# Actions on the whole company's books, never tied to one project: the same rule.
COMPANY_WIDE = {
    "/finance/accounting/financial-year":     ("accounting_financial_year",),
    "/finance/accounting/historical-posting": ("accounting_posting_status",),
    "/finance/accounting/fix-gst-lines":      ("accounting_posting_status",),
}

# POSTs that only read a file and save nothing. The id in their URL is not a record of the
# module (here a supplier's), so it must not be looked up as one: EDIT on the page in any of
# the user's projects is enough.
READ_ONLY = {
    "/resource/dlr/labour-sheet-match": ("dlr",),
}

_SORTED_PREFIXES = sorted([*RULES, *COMPANY_WIDE, *READ_ONLY], key=len, reverse=True)
_model_cache = {}


def _model(ref):
    if ref not in _model_cache:
        mod, cls = ref.split(":")
        _model_cache[ref] = getattr(importlib.import_module(f"app.models.{mod}"), cls)
    return _model_cache[ref]


def _match(path):
    for p in _SORTED_PREFIXES:
        if path == p or path.startswith(p + "/"):
            return p
    return None


def _payload_project_codes():
    """Every project named in the request, in order. The guard must not check one of them while the
    page uses another, so more than one is refused."""
    body = request.get_json(silent=True) if request.is_json else None
    found = []
    for src in (body or {}, request.form, request.args):
        for key in ("projectCode", "project_code"):
            v = src.get(key) if hasattr(src, "get") else None
            if v and str(v).strip() not in found:
                found.append(str(v).strip())
    return found


def _record_id():
    """First int URL arg, e.g. /edit/<int:indent_id>."""
    for v in (request.view_args or {}).values():
        if isinstance(v, int):
            return v
    return None


def _resolve_project_code(prefix, model_ref, attr):
    rec_id = _record_id()
    if rec_id is not None and attr:
        Model = _model(model_ref)
        rec = Model.query.get(rec_id)
        if rec is None:
            return None, "not_found"
        return getattr(rec, attr, None), None

    # Enquiry is created from an indent and takes its project.
    if prefix == "/resource/enquiry":
        body = request.get_json(silent=True) or {}
        indent_id = body.get("indentId") or request.form.get("indentId")
        if indent_id:
            from app.models.indent_master import IndentMaster
            ind = IndentMaster.query.get(indent_id)
            return (ind.project_code if ind else None), None

    codes = _payload_project_codes()
    if len(codes) > 1:
        return None, "two_projects"
    return (codes[0] if codes else None), None


def _user_has_edit(project_code, user_id, page_codes):
    from app.models.project import Project
    from app.modules.setting.permission_service import get_user_permissions
    project = Project.query.filter_by(project_code=project_code).first()
    if not project:
        return False
    perms = get_user_permissions(project.id, user_id) or {}
    return any(perms.get(f"{pc}.EDIT") for pc in page_codes)


def _may_act_company_wide(user_id, page_codes, any_project=False):
    """EDIT on the page in the project the user is working in (any of theirs when the token names
    none, or with any_project), or an admin."""
    from app.middleware.role_middleware import role_of
    from app.models.project_role import ProjectUserRole
    from app.modules.setting.permission_service import get_user_permissions
    current = None if any_project else get_jwt().get("projectId")
    projects = [current] if current else [
        pid for (pid,) in ProjectUserRole.query.with_entities(ProjectUserRole.project_id)
        .filter_by(user_id=user_id).distinct()]
    for pid in projects:
        perms = (get_user_permissions(pid, user_id) or {}) if pid else {}
        if any(perms.get(f"{pc}.EDIT") for pc in page_codes):
            return True
    return role_of(user_id) in ADMIN_ROLES


def _is_preview(prefix):
    """Historical Posting's "dry run" only counts; nothing is saved."""
    return prefix == "/finance/accounting/historical-posting" \
        and bool((request.get_json(silent=True) or {}).get("dry_run"))


def _has_valid_token():
    """False for a missing/invalid token, so the route's own @login_required
    answers 401. Any other error (e.g. DB down) is raised: never fail open."""
    try:
        verify_jwt_in_request()
        return True
    except (JWTExtendedException, PyJWTError):
        return False


def register_project_guard(app):

    @app.before_request
    def project_permission_guard():
        if request.method not in WRITE_METHODS:
            return None

        prefix = _match(request.path)
        if not prefix:
            return None

        segments = set(request.path[len(prefix):].strip("/").split("/"))
        if segments & APPROVAL_ACTIONS:
            return None

        if not _has_valid_token():
            return None

        if get_jwt().get("role") == "super_admin":
            from app.middleware.role_middleware import role_of
            if role_of(get_jwt_identity()) == "super_admin":   # still one now, not only at login
                return None

        user_id = int(get_jwt_identity())
        if prefix in COMPANY_WIDE:
            if _is_preview(prefix) or _may_act_company_wide(user_id, COMPANY_WIDE[prefix]):
                return None
            return res("You need edit permission for this page to do this", [], 403)

        if prefix in READ_ONLY:
            if _may_act_company_wide(user_id, READ_ONLY[prefix], any_project=True):
                return None
            return res("You need edit permission for this page to do this", [], 403)

        page_codes, model_ref, attr = RULES[prefix]

        project_code, err = _resolve_project_code(prefix, model_ref, attr)
        if err == "not_found":
            return None  # the route returns its own 404
        if err == "two_projects":
            return res("The request names two different projects", [], 400)
        if not project_code:
            if prefix in NULLABLE_PROJECT:
                if _may_act_company_wide(user_id, page_codes):
                    return None
                return res("You need edit permission for this page for company-level entries", [], 403)
            return res("projectCode required", [], 400)

        if not _user_has_edit(project_code, user_id, page_codes):
            return res(
                f"You do not have edit permission for this page in project {project_code}",
                [], 403,
            )
        return None

import os

from flask import Flask
from .config import Config
from .extensions import db, jwt, bcrypt, migrate
# from .FUN.socket import socketio
# from .FUN.error_sound import register_error_sound_handlers

from flask_cors import CORS
from .middleware.maintenance import register_maintenance_middleware
from .middleware.project_guard import register_project_guard

def create_app():
    # logging first, so everything below (and every module logger) is captured
    from .logging_config import configure_logging, register_request_logging
    configure_logging()

    app = Flask(__name__)
    CORS(app, resources={r"/*": {"origins": "*"}}, supports_credentials=True)
    app.config.from_object(Config)

    # init extensions
    db.init_app(app)
    jwt.init_app(app)
    bcrypt.init_app(app)
    migrate.init_app(app, db)

    # optional Redis cache: bump cached namespaces after a commit touching
    # their tables (app/utils/cache_invalidation.py); no-op while Redis is off
    from .utils.cache_invalidation import register_cache_invalidation
    register_cache_invalidation(app)

    # GET requests: related records are fetched for all rows at once (app/utils/batch_reads.py)
    from .utils.batch_reads import register_batch_reads
    register_batch_reads(app)

    # auth models — must be imported so Alembic detects the table
    from .models import tokenBlocklist  # noqa — registers TokenBlocklist with Alembic
    from .models import employeeConsent  # noqa — registers EmployeeConsent with Alembic

    # maintenance model — must be imported so Alembic detects the table
    from .models import maintenance_txn  # noqa
    from .models import manpower  # noqa — registers ManpowerWorker with Alembic
    from .models import dlrMaster  # noqa — registers DlrMaster, DlrItem with Alembic
    from .models import pmMaster  # noqa — registers PMMaster, PMServiceHistory, PMServiceSchedule
    from .models import whatsapp_log  # noqa — registers WhatsappLog with Alembic
    from .models import delete_request  # noqa — registers DeleteRequest with Alembic
    from .models import rebackRequest  # noqa — registers RebackRequest with Alembic
    from .models import runtime_store  # noqa — registers RuntimeStore with Alembic
    from .models import aiUsage  # noqa — registers AiUsage with Alembic
    from .models import finAdvisor  # noqa — registers FinAlert, FinInsight with Alembic

    # request id + one log line per request (registered before the maintenance
    # guard, so requests it blocks are logged too)
    register_request_logging(app)



    # JSON goes out compressed. Flask runs these hooks last to first: registered before every hook
    # that changes the answer (pages, guest mask), so it packs the final one.
    from .response import register_compression
    register_compression(app)

    # JSON answer + rollback + log for errors no module handled
    from .error_handlers import register_error_handlers
    register_error_handlers(app)

    # uniform ?page=&limit= on every list API (app/utils/pagination.py)
    from .utils.pagination import register_pagination
    register_pagination(app)

    # GUEST users: mask company identity + contact details (app/utils/guest_mask.py)
    from .utils.guest_mask import register_guest_mask
    register_guest_mask(app)

    # Master ID: only the master screens before entering a user; checks + records writes inside one
    from .modules.master_access.guard import register_master_guard
    register_master_guard(app)

    # /health/live, /health/ready, /health/modules
    from .health import health_bp
    app.register_blueprint(health_bp, url_prefix="/health")

    # maintenance middleware
    register_maintenance_middleware(app)

    # project permission guard on write APIs (page.EDIT in the record's project)
    register_project_guard(app)

    # uploads: documents and pictures only, checked before the route runs (app/utils/upload_check.py)
    from .utils.upload_check import register_upload_check
    register_upload_check(app)
    # socketio.init_app(app)

    # FUN: error sound on every error
    # register_error_sound_handlers(app)

    # register routes
    from .modules.auth.routes import auth_bp
    app.register_blueprint(auth_bp, url_prefix="/auth")

    from .modules.master_access.routes import master_access_bp
    app.register_blueprint(master_access_bp, url_prefix="/master-access")

    from .modules.consent.routes import consent_bp
    app.register_blueprint(consent_bp, url_prefix="/auth/consent")

    from .modules.setting.routes import setting_bp
    app.register_blueprint(setting_bp, url_prefix="/setting")

    from .modules.company.routes import company_bp
    app.register_blueprint(company_bp, url_prefix="/compny")

    from .modules.master.routes import master_bp
    app.register_blueprint(master_bp, url_prefix="/master")

    from .modules.resources.indent.routes import indent_bp
    app.register_blueprint(indent_bp, url_prefix="/resource/indent")

    from .modules.resources.enquiry.routes import enquiry_bp
    app.register_blueprint(enquiry_bp, url_prefix="/resource/enquiry")
    from .modules.resources.order.routes import order_bp
    app.register_blueprint(order_bp, url_prefix="/resource/order")

    from .modules.resources.grn.routes import grn_bp
    app.register_blueprint(grn_bp, url_prefix="/resource/grn")

    from .modules.resources.gin.routes import gin_bp
    app.register_blueprint(gin_bp, url_prefix="/resource/gin")

    from .modules.resources.stock.routes import stock_bp
    app.register_blueprint(stock_bp, url_prefix="/resource/stock")

    from .modules.resources.srn.routes import srn_bp
    app.register_blueprint(srn_bp, url_prefix="/resource/srn")

    from .modules.resources.vendor_billing_grn.routes import bvs_bp
    app.register_blueprint(bvs_bp, url_prefix="/resource/bvs")

    from .modules.resources.vendor_billing_srn.routes import bss_bp
    app.register_blueprint(bss_bp, url_prefix="/resource/bss")

    from .modules.resources.machinery_mgmt.routes import machinery_bp
    app.register_blueprint(machinery_bp, url_prefix="/resource/machinery")

    from .modules.resources.dc.routes import dc_bp
    app.register_blueprint(dc_bp, url_prefix="/resource/dc")

    from .modules.logistics.transit_request.routes import tr_bp
    app.register_blueprint(tr_bp, url_prefix="/logistics/transit-request")

    from .modules.logistics.bill_register.routes import lb_bp
    app.register_blueprint(lb_bp, url_prefix="/logistics/bill-register")

    from .modules.resources.manpower.routes import manpower_bp
    app.register_blueprint(manpower_bp, url_prefix="/resource/manpower")

    from .modules.resources.dlr.routes import dlr_bp
    app.register_blueprint(dlr_bp, url_prefix="/resource/dlr")

    from .modules.resources.machinery_mgmt.pm_id_routes import pm_id_bp
    app.register_blueprint(pm_id_bp, url_prefix="/resource/machinery/pm-id")

    from .modules.resources.machinery_mgmt.service_history_routes import service_history_bp
    app.register_blueprint(service_history_bp, url_prefix="/resource/machinery/service-history")

    from .modules.resources.machinery_mgmt.service_schedule_routes import service_schedule_bp
    app.register_blueprint(service_schedule_bp, url_prefix="/resource/machinery/service-schedule")

    from .modules.project_mgmt.register.drawing_register.routes import drawing_register_bp
    app.register_blueprint(drawing_register_bp, url_prefix="/project-mgmt/register/drawing-register")

    from .modules.resources.order_projectwork.routes import pw_order_bp
    app.register_blueprint(pw_order_bp, url_prefix="/resource/pw-order")

    from .modules.project.routes import project_bp
    app.register_blueprint(project_bp, url_prefix="/project")

    from .modules.project_mgmt.register.concrete_registry.routes import concrete_registry_bp
    app.register_blueprint(concrete_registry_bp, url_prefix="/project-mgmt/register/concrete-registry")

    from .modules.search.routes import search_bp
    app.register_blueprint(search_bp, url_prefix="/search")

    # deep search: quick master search + 360 view (vendor / item)
    from .modules.search.deep_routes import deep_search_bp
    app.register_blueprint(deep_search_bp, url_prefix="/search")

    from .modules.billing.bill_receive_register.routes import brr_bp
    app.register_blueprint(brr_bp, url_prefix="/billing/brr")

    from .modules.billing.brr_billing.routes import brb_bp
    app.register_blueprint(brb_bp, url_prefix="/billing/brb")

    from .modules.billing.payment_request.routes import payment_request_bp
    app.register_blueprint(payment_request_bp, url_prefix="/billing/payment-request")

    from .modules.traceability.routes import traceability_bp
    app.register_blueprint(traceability_bp, url_prefix="/traceability")

    from .modules.suggestions.routes import suggestions_bp
    app.register_blueprint(suggestions_bp, url_prefix="/suggestions")

    from .modules.workflow.routes import workflow_bp
    app.register_blueprint(workflow_bp, url_prefix="/workflow")

    from .modules.resources.batching_plant.routes import batching_bp
    app.register_blueprint(batching_bp, url_prefix="/resource/batching")

    from .models import batchingPlant  # noqa — registers BatchingPlantMaster with Alembic

    from .modules.project_mgmt.register.bbs_register.routes import bbs_register_bp
    app.register_blueprint(bbs_register_bp, url_prefix="/project-mgmt/register/bbs-register")

    from .models import bbsRegister  # noqa — registers BbsRegister with Alembic

    from .modules.project_mgmt.register.hindrance_register.routes import hindrance_register_bp
    app.register_blueprint(hindrance_register_bp, url_prefix="/project-mgmt/register/hindrance-register")

    from .models import hindranceRegister  # noqa — registers HindranceRegister with Alembic

    # Daily Progress Report: site photos → AI → daily report
    from .modules.project_mgmt.site_report.routes import dpr_bp
    app.register_blueprint(dpr_bp, url_prefix="/project-mgmt/dpr")

    from .models import siteReport  # noqa — registers SitePhoto / DailyProgressReport with Alembic

    from .modules.project_mgmt.custom_billing.billing.routes import billing_bp
    app.register_blueprint(billing_bp, url_prefix="/project-mgmt/billing")

    from .modules.project_mgmt.custom_billing.og_sale_order.routes import og_sale_order_bp
    app.register_blueprint(og_sale_order_bp, url_prefix="/project-mgmt/og-sale-order")

    from .modules.project_mgmt.custom_billing.uncertain_allocation.routes import ua_bp
    app.register_blueprint(ua_bp, url_prefix="/project-mgmt/uncertain-allocation")

    from .models import billingMaster        # noqa — registers BillingMaster, BillingItem with Alembic
    from .models import ogSaleOrder          # noqa — registers OgSaleOrderMaster, OgSaleOrderItem with Alembic
    from .models import uncertainAllocation  # noqa — registers UncertainAllocationMaster, UncertainAllocationLine with Alembic

    from .modules.project_mgmt.contract.budget.routes import budget_bp
    app.register_blueprint(budget_bp, url_prefix="/project-mgmt/contract/budget")
    from .models import budget  # noqa — registers BudgetMaster, BudgetItem, BudgetItemCCCode with Alembic

    from .modules.asset_management.routes import asset_bp
    app.register_blueprint(asset_bp, url_prefix="/asset-management")

    from .modules.project_mgmt.planning.routes import planning_bp
    app.register_blueprint(planning_bp, url_prefix="/project-mgmt/planning")
    from .models import planning  # noqa — registers L1 / Monthly / Micro / Progress / Promise tables

    from .modules.finance.sale_bill.routes import sale_bill_bp
    app.register_blueprint(sale_bill_bp, url_prefix="/finance/sale-bill")

    from .models import saleBill  # noqa — registers SaleBillMaster, SaleBillItem, SaleBillGst with Alembic

    from .modules.finance.purchase_bill.routes import purchase_bill_bp
    app.register_blueprint(purchase_bill_bp, url_prefix="/finance/purchase-bill")

    from .models import purchaseBill  # noqa — registers PurchaseBillMaster, PurchaseBillItem, PurchaseBillGst with Alembic

    from .modules.finance.sale_receipt.routes import sale_receipt_bp
    app.register_blueprint(sale_receipt_bp, url_prefix="/finance/sale-receipt")

    from .modules.finance.sale_receipt_billing.routes import sale_receipt_billing_bp
    app.register_blueprint(sale_receipt_billing_bp, url_prefix="/finance/sale-receipt-billing")

    from .models import saleReceipt         # noqa — registers SaleReceiptMaster with Alembic
    from .models import saleReceiptBilling  # noqa — registers SaleReceiptBillingMaster, SaleReceiptItem, SaleReceiptGst with Alembic

    from .modules.finance.contra_entry.routes import contra_entry_bp
    app.register_blueprint(contra_entry_bp, url_prefix="/finance/contra-entry")

    from .models import contraEntry  # noqa — registers ContraEntryMaster, ContraEntryLine with Alembic

    from .modules.finance.debit_note.routes import debit_note_bp
    app.register_blueprint(debit_note_bp, url_prefix="/finance/debit-note")

    from .models import debitNote  # noqa — registers DebitNoteMaster, DebitNoteItem, DebitNoteGst with Alembic

    from .modules.finance.credit_note.routes import credit_note_bp
    app.register_blueprint(credit_note_bp, url_prefix="/finance/credit-note")
    from .modules.finance.invoices.routes import invoices_bp
    app.register_blueprint(invoices_bp, url_prefix="/finance/invoices")

    from .models import creditNote  # noqa — registers CreditNoteMaster, CreditNoteItem, CreditNoteGst with Alembic

    from .modules.finance.payment_voucher.routes import payment_voucher_bp
    app.register_blueprint(payment_voucher_bp, url_prefix="/finance/payment-voucher")

    from .models import paymentVoucher  # noqa — registers PaymentVoucherMaster, PaymentVoucherItem, PaymentVoucherGst with Alembic

    from .modules.finance.bill_payment.routes import bill_payment_bp
    app.register_blueprint(bill_payment_bp, url_prefix="/finance/bill-payment")
    from .modules.finance.advance_adjustment.routes import advance_adjustment_bp
    app.register_blueprint(advance_adjustment_bp, url_prefix="/finance/advance-adjustment")
    from .modules.finance.cash_flow.routes import cash_flow_bp
    app.register_blueprint(cash_flow_bp, url_prefix="/finance/cash-flow")
    from .modules.finance.fund_head.routes import fund_head_bp
    app.register_blueprint(fund_head_bp, url_prefix="/finance/fund-head")
    from .modules.finance.fund_head.ledger import register_listeners as _fund_head_listeners
    _fund_head_listeners()   # keeps fund-head balances in step with receipts / payments / transfers

    from .models import billPaymentReceipt  # noqa — registers BillPaymentReceiptMaster, BillPaymentReceiptItem, BillPaymentReceiptGst with Alembic

    from .modules.finance.journal_entry.routes import journal_entry_bp
    app.register_blueprint(journal_entry_bp, url_prefix="/finance/journal-entry")

    from .modules.finance.profit_loss.routes import profit_loss_bp
    app.register_blueprint(profit_loss_bp, url_prefix="/finance/profit-loss")

    from .modules.finance.balance_sheet.routes import balance_sheet_bp
    app.register_blueprint(balance_sheet_bp, url_prefix="/finance/balance-sheet")

    from .models import journalEntry  # noqa — registers JournalEntryMaster, JournalEntryLine with Alembic

    from .modules.finance.petty_cash.budget.routes import petty_cash_budget_bp
    app.register_blueprint(petty_cash_budget_bp, url_prefix="/finance/petty-cash/budget")

    from .modules.finance.petty_cash.docket_voucher.routes import petty_cash_docket_voucher_bp
    app.register_blueprint(petty_cash_docket_voucher_bp, url_prefix="/finance/petty-cash/docket-voucher")
    from .modules.finance.bank_statement.routes import bank_statement_bp
    app.register_blueprint(bank_statement_bp, url_prefix="/finance/bank-statement")
    from .modules.finance.bank_api.routes import bank_api_bp
    app.register_blueprint(bank_api_bp, url_prefix="/finance/bank-api")
    from .models import bankPayout  # noqa — registers BankPayout, BankApiLog with Alembic

    from .modules.issue_tracker.routes import issue_tracker_bp
    app.register_blueprint(issue_tracker_bp, url_prefix="/issue-tracker")

    # Page guide (F1): "Was this helpful?" feedback
    from .modules.guide.routes import guide_bp
    app.register_blueprint(guide_bp, url_prefix="/guide")

    # Connect To-Do: personal "whom to call, when" list with WhatsApp reminders
    from .modules.connect_todo.routes import connect_todo_bp
    app.register_blueprint(connect_todo_bp, url_prefix="/connect-todo")

    from .models import pettyCashBudget        # noqa — registers PettyCashBudget, PettyCashBudgetDetail, PettyCashBudgetRevision
    from .models import pettyCashDocketVoucher  # noqa — registers PettyCashDocketVoucher, PettyCashDocketVoucherDetail

    from .modules.finance.petty_cash.ledger.routes import petty_cash_ledger_bp
    app.register_blueprint(petty_cash_ledger_bp, url_prefix="/finance/petty-cash/ledger")

    from .modules.finance.journal_entry.journal_voucher.routes import journal_voucher_bp
    app.register_blueprint(journal_voucher_bp, url_prefix="/finance/journal-entry/journal-voucher")

    from .models import journalVoucher      # noqa — registers PettyCashJournalVoucher, PettyCashJournalLine

    from .modules.finance.vendor_ledger.routes import vendor_ledger_bp
    app.register_blueprint(vendor_ledger_bp, url_prefix="/finance/vendor-ledger")

    from .modules.finance.my_ledger.routes import my_ledger_bp
    app.register_blueprint(my_ledger_bp, url_prefix="/finance/my-ledger")

    from .modules.finance.accounting.routes import accounting_bp
    app.register_blueprint(accounting_bp, url_prefix="/finance/accounting")

    from .modules.finance.advisor.routes import advisor_bp
    app.register_blueprint(advisor_bp, url_prefix="/finance/advisor")

    from .models import accounting  # noqa — registers AccountingLedger, AccountingLedgerLine, FinancialYear

    from .modules.communication.routes import wa_bp
    app.register_blueprint(wa_bp)

    from .modules.ai import ai_bp
    app.register_blueprint(ai_bp)

    # HR models — register with Alembic
    from .models import employee      # noqa
    from .models import recruitment   # noqa
    from .models import payrollModel  # noqa
    from .models import performanceModel  # noqa

    # HR blueprints
    from .modules.hr.employee.routes import employee_bp
    app.register_blueprint(employee_bp, url_prefix="/hr/employee")

    from .modules.hr.recruitment.routes import recruitment_bp
    app.register_blueprint(recruitment_bp, url_prefix="/hr/recruitment")

    from .modules.hr.careers.routes import careers_bp
    app.register_blueprint(careers_bp, url_prefix="/hr/careers")

    from .modules.hr.notices.routes import notices_bp
    app.register_blueprint(notices_bp, url_prefix="/hr/notices")

    from .modules.hr.kra.routes import kra_bp
    app.register_blueprint(kra_bp, url_prefix="/hr/kra")

    from .modules.hr.payroll.routes import payroll_bp
    app.register_blueprint(payroll_bp, url_prefix="/hr/payroll")

    from .modules.hr.performance.routes import performance_bp
    app.register_blueprint(performance_bp, url_prefix="/hr/performance")

    from .models import onboarding  # noqa — registers OnboardingTask with Alembic

    from .modules.hr.onboarding.routes import onboarding_bp
    app.register_blueprint(onboarding_bp, url_prefix="/hr/onboarding")

    from .models import hr_letter, employee_exit  # noqa — registers HrLetter / EmployeeExit with Alembic
    from .modules.hr.letters.routes import letters_bp
    app.register_blueprint(letters_bp, url_prefix="/hr/letters")
    from .modules.hr.exit.routes import exit_bp
    app.register_blueprint(exit_bp, url_prefix="/hr/exit")
    from .models import hr_time  # noqa — attendance / leave / statutory tables
    from .modules.hr.timeoff.routes import leave_bp, attendance_bp, statutory_bp
    app.register_blueprint(leave_bp, url_prefix="/hr/leave")
    app.register_blueprint(attendance_bp, url_prefix="/hr/attendance")
    app.register_blueprint(statutory_bp, url_prefix="/hr/statutory")
    from .modules.hr.dashboard.routes import hr_dashboard_bp
    app.register_blueprint(hr_dashboard_bp, url_prefix="/hr/dashboard")

    from .models import orgStructure  # noqa — registers OrgNode with Alembic
    from .modules.hr.org.routes import org_bp
    app.register_blueprint(org_bp, url_prefix="/hr/org-structure")

    from .models import gang_tracker  # noqa — registers GangMember & GangFollowupLog with Alembic
    from .modules.hr.gang_tracker.routes import gang_tracker_bp
    app.register_blueprint(gang_tracker_bp, url_prefix="/hr/gang-tracker")

    # MIS — Self Task
    from .models import misTask  # noqa — registers MisTask, MisActivity with Alembic
    from .modules.mis.task.routes import mis_task_bp
    app.register_blueprint(mis_task_bp, url_prefix="/mis/tasks")

    # MIS — Follow-up board (sprints → agendas → relay steps)
    from .models import misFollowup  # noqa — registers MisSprint, MisFollowup, MisFollowupStep
    from .modules.mis.sprint.routes import mis_sprint_bp
    from .modules.mis.followup.routes import mis_followup_bp
    app.register_blueprint(mis_sprint_bp, url_prefix="/mis/sprints")
    app.register_blueprint(mis_followup_bp, url_prefix="/mis/followups")

    # MIS — Boards (Azure Boards style work items: Epic → Feature → PBI/Bug → Task)
    from .modules.mis.workitem.routes import mis_workitem_bp
    app.register_blueprint(mis_workitem_bp, url_prefix="/mis/work-items")

    # MIS — Schedule Compliance report
    from .modules.mis.compliance import mis_compliance_bp
    app.register_blueprint(mis_compliance_bp, url_prefix="/mis/compliance")

    from .modules.communication.chatting.routes import comm_bp
    app.register_blueprint(comm_bp, url_prefix="/comm")

    # Edox Drive connection (new; does not change how files are uploaded)
    from .modules.drive_bridge.routes import drive_bridge_bp
    app.register_blueprint(drive_bridge_bp, url_prefix="/drive-bridge")
    from .modules.drive_bridge.register_routes import document_register_bp
    app.register_blueprint(document_register_bp, url_prefix="/document-register")

    # from .modules.communication.frontend_route import frontend_bp
    # app.register_blueprint(frontend_bp)

    # from .modules.tracking.presence_routes import presence_bp
    # from .modules.tracking.activity_routes import activity_bp
    # app.register_blueprint(presence_bp, url_prefix="/tracking")
    # app.register_blueprint(activity_bp, url_prefix="/tracking")

    # (the JWT secret used to be printed here — never log secrets)
    import logging
    logging.getLogger(__name__).info("App created")
    if len(os.getenv("JWT_SECRET_KEY") or "") < 32:
        logging.getLogger(__name__).warning("JWT_SECRET_KEY is missing or shorter than 32 characters; set it in .env")

    # Monthly email reports scheduler
    from .scheduler import init_scheduler
    init_scheduler(app)

    from .modules.delete_manager.routes import delete_manager_bp
    app.register_blueprint(delete_manager_bp, url_prefix="")

    return app
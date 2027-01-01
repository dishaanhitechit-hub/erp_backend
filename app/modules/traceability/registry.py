# app/modules/traceability/registry.py
"""
Single description of every document and line type the Traceability
Workbench understands, and of every relationship between them that
actually exists in the schema. Nothing here is inferred from item codes
or names.
"""

from app.models.indent_master import IndentMaster
from app.models.indent_item import IndentItem
from app.models.orderMaster import OrderMaster, OrderItem
from app.models.ORDER_projectwork import ProjectWorkOrderMaster, ProjectWorkOrderItem
from app.models.grnMaster import GrnMaster, GrnItem
from app.models.srnMaster import SrnMaster, SrnItem
from app.models.ginMaster import GinMaster, GinItem
from app.models.dcMaster import DcMaster, DcItem
from app.models.brrMaster import BrrMaster
from app.models.brbMaster import BrbMaster, BrbItem
from app.models.bvsMaster import BvsMaster, BvsItem
from app.models.bssMaster import BssMaster, BssItem
from app.models.purchaseBill import PurchaseBillMaster
from app.models.billPaymentReceipt import BillPaymentReceiptMaster
from app.models.ogSaleOrder import OgSaleOrderMaster
from app.models.saleBill import SaleBillMaster
from app.models.saleReceipt import SaleReceiptMaster
from app.models.saleReceiptBilling import SaleReceiptBillingMaster
from app.models.billingMaster import BillingMaster  # Claim + Certified bills (split by `mode`)
from app.models.contraEntry import ContraEntryMaster
from app.models.pettyCashDocketVoucher import PettyCashDocketVoucher
# Documents added later (see EXT_* below): every one is linked by a real column.
from app.models.enquiry_master import EnquiryMaster
from app.models.transitRequest import TransitRequest
from app.models.logisticsBill import LogisticsBill, LogisticsBillChallan
from app.models.paymentRequest import PaymentRequestMaster
from app.models.advanceAdjustment import AdvanceAdjustmentMaster
from app.models.journalEntry import JournalEntryMaster
from app.models.debitNote import DebitNoteMaster
from app.models.creditNote import CreditNoteMaster
from app.models.bankPayout import BankPayout
from app.models.budget import BudgetMaster
from app.models.ogSaleOrder import OgSaleOrderAmendment
from app.models.dlrMaster import DlrMaster
from app.models.machineryLogBook import MachineryLogBook
from app.models.batchingPlant import BatchingPlantMaster
from app.models.assetMgmt import AssetLoan
from app.models.journalVoucher import PettyCashJournalVoucher, PettyCashJournalLine
from app.models.uncertainAllocation import (
    UncertainAllocationMaster, UncertainAllocationLine, UncertifiedHoldRelease,
)


# Lifecycle stages, in order (the "lanes" of the flow).
STAGES = [
    ("REQUISITION", "Requisition"),
    ("ORDERING", "Ordering"),
    ("RECEIPT", "Receipt"),
    ("INVENTORY", "Issue & Transfer"),
    ("BILLING", "Supplier Billing"),
    ("ACCOUNTS", "Accounts"),
    ("PAYMENT", "Payment"),
    # Sales lifecycle
    ("SALES_ORDER", "Sales Order"),
    ("SALES_CLAIM", "Claim Bill"),
    ("SALES_CERTIFIED", "Certified Bill"),
    ("SALES_INVOICE", "Sales Invoice"),
    ("SALES_RECEIPT", "Sales Receipt"),
    # Standalone financial documents
    ("FINANCE", "Finance"),
]
STAGE_INDEX = {k: i for i, (k, _) in enumerate(STAGES)}


# model, number / date / status columns, project columns, permission page codes,
# stage, flow ("MATERIAL" / "SERVICE" / "COMMON"), header amount column.
DOC_TYPES = {
    "INDENT": dict(
        label="Indent", model=IndentMaster, no="indent_no", date="indent_date",
        projects=("project_code",), pages=("indent",), stage="REQUISITION", flow="MATERIAL",
        line="INDENT_LINE", amount=None,
    ),
    "ORDER": dict(
        label="Material Order", model=OrderMaster, no="order_no", date="order_date",
        projects=("project_code",), pages=("order",), stage="ORDERING", flow="MATERIAL",
        line="ORD_LINE", amount="total_amount",
    ),
    "PW_ORDER": dict(
        label="Service Order", model=ProjectWorkOrderMaster, no="order_no", date="order_date",
        projects=("project_code",), pages=("order",), stage="ORDERING", flow="SERVICE",
        line="PW_LINE", amount="total_amount",
    ),
    "GRN": dict(
        label="GRN", model=GrnMaster, no="grn_no", date="grn_date",
        projects=("project_code",), pages=("goods_received_note",), stage="RECEIPT", flow="MATERIAL",
        line="GRN_LINE", amount=None,
    ),
    "SRN": dict(
        label="SRN", model=SrnMaster, no="srn_no", date="srn_date",
        projects=("project_code",), pages=("service_received_note", "goods_received_note"),
        stage="RECEIPT", flow="SERVICE", line="SRN_LINE", amount=None,
    ),
    "GIN": dict(
        label="GIN", model=GinMaster, no="gin_no", date="gin_date",
        projects=("project_code",), pages=("goods_issue_note",), stage="INVENTORY", flow="MATERIAL",
        line="GIN_LINE", amount=None,
    ),
    "DC": dict(
        label="Delivery Challan", model=DcMaster, no="dc_no", date="challan_date",
        projects=("from_project_code", "to_project_code"), pages=("delivery_challan",),
        stage="INVENTORY", flow="MATERIAL", line="DC_LINE", amount=None,
    ),
    "BRR": dict(
        label="Bill Receive Register", model=BrrMaster, no="brr_no", date="brr_date",
        projects=("project_code",), pages=("bill_receive_register",), stage="BILLING", flow="COMMON",
        line=None, amount="total_amount",
    ),
    "BRB": dict(
        label="BRR Billing (BRB)", model=BrbMaster, no="brb_no", date="brb_date",
        projects=("project_code",), pages=("bill_receive_register",), stage="BILLING", flow="COMMON",
        line="BRB_LINE", amount="total_amount",
    ),
    "BVS": dict(
        label="Vendor Billing GRN (legacy)", model=BvsMaster, no="bvs_no", date="bvs_date",
        projects=("project_code",), pages=("bill_receive_register",), stage="BILLING", flow="MATERIAL",
        line="BVS_LINE", amount="total_amount", legacy=True,
    ),
    "BSS": dict(
        label="Vendor Billing SRN (legacy)", model=BssMaster, no="bss_no", date="bss_date",
        projects=("project_code",), pages=("bill_receive_register",), stage="BILLING", flow="SERVICE",
        line="BSS_LINE", amount="total_amount", legacy=True,
    ),
    "PURCHASE_BILL": dict(
        label="Purchase Bill", model=PurchaseBillMaster, no="purchase_bill_no", date="processing_date",
        projects=("project_code",), pages=("purchases",), stage="ACCOUNTS", flow="COMMON",
        line=None, amount="total_invoice_amount",
    ),
    "BILL_PAYMENT": dict(
        label="Bill Payment", model=BillPaymentReceiptMaster, no="receipt_no", date="payment_date",
        projects=("project_code",), pages=("payment",), stage="PAYMENT", flow="COMMON",
        line=None, amount="total_invoice_amount",
    ),
    # ── Sales lifecycle ───────────────────────────────────────────
    "OG_SALE_ORDER": dict(
        label="OG Sale Order", model=OgSaleOrderMaster, no="erp_no", date="og_sale_order_date",
        projects=("project_code",), pages=("sale_order",), stage="SALES_ORDER", flow="SALES",
        line=None, amount="total_amount",
    ),
    # Claim + Certified bills share billing_master; `row_filter` selects by mode.
    # billing_no (manual ref, ~all rows) is the display number; amount is this bill with GST
    # (total_claim is a running total: adding it up counts earlier bills again).
    "CLAIM_BILL": dict(
        label="Claim Bill", model=BillingMaster, no="billing_no", date="billing_date",
        projects=("project_code",), pages=("sale_claim_bill",), stage="SALES_CLAIM", flow="SALES",
        line=None, amount="bill_total",
        row_filter=lambda m: m.mode == "sale_claim_bill",
    ),
    "CERTIFIED_BILL": dict(
        label="Certified Bill", model=BillingMaster, no="billing_no", date="billing_date",
        projects=("project_code",), pages=("sale_certified_bill",), stage="SALES_CERTIFIED", flow="SALES",
        line=None, amount="bill_total",
        row_filter=lambda m: m.mode == "sale_certified_bill",
    ),
    "SALE_BILL": dict(
        label="Sales Invoice", model=SaleBillMaster, no="sale_bill_no", date="invoice_date",
        projects=("project_code",), pages=("sale",), stage="SALES_INVOICE", flow="SALES",
        line=None, amount="total_invoice_amount",
    ),
    # SaleReceiptMaster has no workflow_status column (no_workflow=True signals this to flow_service)
    "SALE_RECEIPT": dict(
        label="Sale Receipt", model=SaleReceiptMaster, no="receipt_no", date="entry_date",
        projects=("project_code",), pages=("receipt",), stage="SALES_RECEIPT", flow="SALES",
        line=None, amount="total_amount", no_workflow=True,
    ),
    "SALE_RECEIPT_BILLING": dict(
        label="Sale Receipt Billing", model=SaleReceiptBillingMaster, no="srb_no", date="srb_date",
        projects=("project_code",), pages=("receipt",), stage="SALES_RECEIPT", flow="SALES",
        line=None, amount="total_invoice_amount",
    ),
    # ── Standalone financial documents ───────────────────────────
    # Contra Entry: bank↔cash transfer — no FK to procurement or sales
    "CONTRA_ENTRY": dict(
        label="Contra Entry", model=ContraEntryMaster, no="voucher_no", date="entry_date",
        projects=("project_code",), pages=("contra",), stage="FINANCE", flow="FINANCE",
        line=None, amount="total_amount",
    ),
    # Petty Cash Docket Voucher — no FK to procurement or sales
    "PETTY_CASH_VOUCHER": dict(
        label="Petty Cash Voucher", model=PettyCashDocketVoucher, no="voucher_no", date="voucher_date",
        projects=("project_code",), pages=("petty_cash",), stage="FINANCE", flow="FINANCE",
        line=None, amount="total_amount",
    ),
}

# ── Documents added later. Page codes = the backend guard's (project_guard.py).
EXT_DOC_TYPES = {
    "ENQUIRY": dict(
        label="Enquiry", model=EnquiryMaster, no="enquiry_no", date="enquiry_date",
        projects=("project_code",), pages=("enquiry",), stage="REQUISITION", flow="MATERIAL",
        line=None, amount=None,
    ),
    "TRANSIT_REQUEST": dict(
        label="Transit Request", model=TransitRequest, no="tr_no", date="request_date",
        projects=("project_code",), pages=("transit_request",), stage="INVENTORY", flow="MATERIAL",
        line=None, amount=None,
    ),
    "LOGISTICS_BILL": dict(
        label="Logistics Bill", model=LogisticsBill, no="lb_no", date="bill_date",
        projects=("project_code",), pages=("logistics_bill_register",), stage="BILLING", flow="MATERIAL",
        line=None, amount="total_amount",
    ),
    "DLR": dict(
        label="Daily Labour Report", model=DlrMaster, no="dlr_no", date="dlr_date",
        projects=("project_code",), pages=("dlr",), stage="RECEIPT", flow="SERVICE",
        line=None, amount=None,
    ),
    "LOG_BOOK": dict(
        label="Machinery Log Book", model=MachineryLogBook, no="log_book_no", date="create_date",
        projects=("project_code",), pages=("log_sheet",), stage="RECEIPT", flow="SERVICE",
        line=None, amount=None,
    ),
    "BATCHING": dict(
        label="Batching Plant Docket", model=BatchingPlantMaster, no="despatch_no", date="production_date",
        projects=("project_code",), pages=("batching_plant",), stage="RECEIPT", flow="SERVICE",
        line=None, amount=None,
    ),
    "ASSET_LOAN": dict(
        label="Asset Loan", model=AssetLoan, no="loan_no", date="issue_date",
        projects=("lender_project_code", "borrower_project_code"), pages=("am_asset_receipt",),
        stage="INVENTORY", flow="MATERIAL", line=None, amount=None, no_workflow=True,
    ),
    "DEBIT_NOTE": dict(
        label="Debit Note", model=DebitNoteMaster, no="debit_note_no", date="entry_date",
        projects=("project_code",), pages=("debit_note",), stage="ACCOUNTS", flow="COMMON",
        line=None, amount="total_amount",
    ),
    "PAYMENT_REQUEST": dict(
        label="Payment Request", model=PaymentRequestMaster, no="pr_no", date="pr_date",
        projects=("project_code",), pages=("payment_request", "payment_request_journal"),
        stage="PAYMENT", flow="COMMON", line=None, amount="requested_amount",
    ),
    "ADVANCE_ADJUSTMENT": dict(
        label="Advance Adjustment", model=AdvanceAdjustmentMaster, no="adjustment_no", date="adjustment_date",
        projects=("project_code",), pages=("payment",), stage="PAYMENT", flow="COMMON",
        line=None, amount="amount",
    ),
    "BANK_PAYOUT": dict(
        label="Bank Payout", model=BankPayout, no="unique_id", date="credit_date",
        projects=("project_code",), pages=("payment",), stage="PAYMENT", flow="COMMON",
        line=None, amount="amount", no_workflow=True,
    ),
    "JOURNAL_ENTRY": dict(
        label="Journal Entry", model=JournalEntryMaster, no="voucher_no", date="entry_date",
        projects=("project_code",), pages=("journal",), stage="FINANCE", flow="FINANCE",
        line=None, amount="total_debit",
    ),
    # Journal Voucher: petty-cash dockets vouchered into one journal
    "JOURNAL_VOUCHER": dict(
        label="Journal Voucher", model=PettyCashJournalVoucher, no="voucher_no", date="voucher_date",
        projects=("project_code",), pages=("journal", "petty_cash"), stage="FINANCE", flow="FINANCE",
        line=None, amount="total_amount",
    ),
    "BUDGET": dict(
        label="Budget", model=BudgetMaster, no="budget_no", date="budget_date",
        projects=("project_code",), pages=("budget_master",), stage="SALES_ORDER", flow="SALES",
        line=None, amount="grand_total",
    ),
    "SALE_ORDER_AMENDMENT": dict(
        label="Sale Order Amendment", model=OgSaleOrderAmendment, no="amendment_no", date="amendment_date",
        projects=("project_code",), pages=("sale_order",), stage="SALES_ORDER", flow="SALES",
        line=None, amount="total_amount",
    ),
    # Uncertified Statement: work claimed but not yet certified, per sale order / bill
    "UNCERTIFIED_STATEMENT": dict(
        label="Uncertified Statement", model=UncertainAllocationMaster, no="ua_no", date="ua_date",
        projects=("project_code",), pages=("uncertified_statement",), stage="SALES_CERTIFIED", flow="SALES",
        line=None, amount="total_difference",
    ),
    "CREDIT_NOTE": dict(
        label="Credit Note", model=CreditNoteMaster, no="credit_note_no", date="entry_date",
        projects=("project_code",), pages=("credit_note",), stage="SALES_INVOICE", flow="SALES",
        line=None, amount="total_amount",
    ),
}
for _k, _m in EXT_DOC_TYPES.items():
    _m["extended"] = True
DOC_TYPES.update(EXT_DOC_TYPES)
EXT_TYPES = set(EXT_DOC_TYPES)


# Line tables: model, header FK column, owning document type, quantity column.
LINE_TYPES = {
    "INDENT_LINE": dict(model=IndentItem, header="indent_id", doc="INDENT", qty="qty"),
    "ORD_LINE": dict(model=OrderItem, header="order_id", doc="ORDER", qty="qty"),
    "PW_LINE": dict(model=ProjectWorkOrderItem, header="order_id", doc="PW_ORDER", qty="qty"),
    "GRN_LINE": dict(model=GrnItem, header="grn_id", doc="GRN", qty="current_received_qty"),
    "SRN_LINE": dict(model=SrnItem, header="srn_id", doc="SRN", qty="current_received_qty"),
    "GIN_LINE": dict(model=GinItem, header="gin_id", doc="GIN", qty="issue_qty"),
    "DC_LINE": dict(model=DcItem, header="dc_id", doc="DC", qty="issue_qty"),
    "BRB_LINE": dict(model=BrbItem, header="brb_id", doc="BRB", qty="billing_qty"),
    "BVS_LINE": dict(model=BvsItem, header="bvs_id", doc="BVS", qty="billing_qty"),
    "BSS_LINE": dict(model=BssItem, header="bss_id", doc="BSS", qty="billing_qty"),
}


# Exact item-level links: (child line type, FK column on child, parent line type, meaning).
LINE_LINKS = [
    ("ORD_LINE", "indent_item_id", "INDENT_LINE", "Ordered"),
    ("GRN_LINE", "order_item_id", "ORD_LINE", "Received"),
    ("GIN_LINE", "order_item_id", "ORD_LINE", "Issued"),
    ("DC_LINE", "order_item_id", "ORD_LINE", "Dispatched"),
    ("SRN_LINE", "pw_order_item_id", "PW_LINE", "Received"),
    ("BRB_LINE", "grn_item_id", "GRN_LINE", "Billed"),
    ("BRB_LINE", "srn_item_id", "SRN_LINE", "Billed"),
    ("BVS_LINE", "grn_item_id", "GRN_LINE", "Billed (legacy)"),
    ("BSS_LINE", "srn_item_id", "SRN_LINE", "Billed (legacy)"),
]

# Header-only links: (child doc type, FK column on child, parent doc type, link kind, meaning).
#   ORDER_LEVEL : relates to the order as a whole, not to particular lines
#   HEADER      : exact document-to-document link
HEADER_LINKS = [
    ("BRR", "order_id", "ORDER", "ORDER_LEVEL", "Bill received"),
    ("BRR", "pw_order_id", "PW_ORDER", "ORDER_LEVEL", "Bill received"),
    ("BRB", "brr_id", "BRR", "HEADER", "Reconciled"),
    ("PURCHASE_BILL", "brr_id", "BRR", "HEADER", "Booked"),
    ("BILL_PAYMENT", "purchase_bill_id", "PURCHASE_BILL", "HEADER", "Paid"),
    # Sales lifecycle (FK-confirmed from models)
    #   OG Sale Order → Claim Bill → Certified Bill → Sales Invoice (via sale_bill_sources, see ASSOC_LINKS)
    ("CLAIM_BILL", "og_sale_order_id", "OG_SALE_ORDER", "HEADER", "Claimed"),
    ("CERTIFIED_BILL", "claim_bill_id", "CLAIM_BILL", "HEADER", "Certified"),
    # Sale Receipt Billing: allocates a receipt against a certified bill, grouped under a Sale Receipt.
    ("SALE_RECEIPT_BILLING", "certified_bill_id", "CERTIFIED_BILL", "HEADER", "Allocated"),
    ("SALE_RECEIPT_BILLING", "receipt_id", "SALE_RECEIPT", "HEADER", "Grouped"),
    # NOTE: direct → OG_SALE_ORDER edges for SALE_BILL and SALE_RECEIPT_BILLING are NOT static
    # header links. Both reach their OG through the certified-bill chain; a *direct* edge is drawn
    # only as a fallback when that chain is absent in-graph (see _build_edges in flow_service).
    # SALE_BILL ↔ CERTIFIED_BILL is a many-to-many via sale_bill_sources (ASSOC_LINKS below).
]

# Header links of the documents added later (same shape as HEADER_LINKS).
# The flow walks these generically in both directions (flow_service._walk_ext).
EXT_HEADER_LINKS = [
    ("ENQUIRY", "indent_id", "INDENT", "HEADER", "Enquired"),
    ("TRANSIT_REQUEST", "order_id", "ORDER", "ORDER_LEVEL", "Transit requested"),
    ("DC", "transit_request_id", "TRANSIT_REQUEST", "HEADER", "Dispatched"),
    ("DLR", "order_id", "PW_ORDER", "ORDER_LEVEL", "Labour reported"),
    ("LOG_BOOK", "party_order_id", "PW_ORDER", "ORDER_LEVEL", "Machinery logged"),
    ("BATCHING", "pw_order_id", "PW_ORDER", "ORDER_LEVEL", "Concrete supplied"),
    ("ASSET_LOAN", "gin_id", "GIN", "HEADER", "Lent"),
    ("DEBIT_NOTE", "purchase_bill_id", "PURCHASE_BILL", "HEADER", "Debit note"),
    ("PAYMENT_REQUEST", "brr_id", "BRR", "HEADER", "Payment requested"),
    ("PAYMENT_REQUEST", "journal_id", "JOURNAL_ENTRY", "HEADER", "Payment requested"),
    ("BILL_PAYMENT", "payment_request_id", "PAYMENT_REQUEST", "HEADER", "Paid"),
    ("BILL_PAYMENT", "journal_entry_id", "JOURNAL_ENTRY", "HEADER", "Paid"),
    ("ADVANCE_ADJUSTMENT", "payment_request_id", "PAYMENT_REQUEST", "HEADER", "Advance adjusted"),
    ("ADVANCE_ADJUSTMENT", "purchase_bill_id", "PURCHASE_BILL", "HEADER", "Adjusted against"),
    ("ADVANCE_ADJUSTMENT", "brr_id", "BRR", "HEADER", "Adjusted against"),
    ("ADVANCE_ADJUSTMENT", "journal_id", "JOURNAL_ENTRY", "HEADER", "Adjusted against"),
    ("BANK_PAYOUT", "bill_payment_id", "BILL_PAYMENT", "HEADER", "Paid out"),
    ("JOURNAL_ENTRY", "recurring_source_id", "JOURNAL_ENTRY", "HEADER", "Recurring copy"),
    ("JOURNAL_VOUCHER", "linked_journal_id", "JOURNAL_ENTRY", "HEADER", "Journal entry of"),
    ("BUDGET", "sale_order_id", "OG_SALE_ORDER", "HEADER", "Budgeted"),
    ("SALE_ORDER_AMENDMENT", "og_sale_order_id", "OG_SALE_ORDER", "HEADER", "Amended"),
    ("CREDIT_NOTE", "sale_bill_id", "SALE_BILL", "HEADER", "Credit note"),
]
HEADER_LINKS.extend(EXT_HEADER_LINKS)

# Bridge-table links of later documents: (model, child doc, child fk, parent doc, parent fk, meaning)
EXT_ASSOC_LINKS = [
    (LogisticsBillChallan, "LOGISTICS_BILL", "lb_id", "DC", "dc_id", "Freight billed"),
    (PettyCashJournalLine, "JOURNAL_VOUCHER", "journal_voucher_id", "PETTY_CASH_VOUCHER", "docket_voucher_id", "Vouchered"),
    # Uncertified Statement lines name the sale order and the bill they hold back;
    # billing_id may be a claim or a certified bill (row_filter keeps the right one)
    (UncertainAllocationLine, "UNCERTIFIED_STATEMENT", "ua_id", "OG_SALE_ORDER", "og_sale_order_id", "Uncertified"),
    (UncertainAllocationLine, "UNCERTIFIED_STATEMENT", "ua_id", "CLAIM_BILL", "billing_id", "Uncertified"),
    (UncertainAllocationLine, "UNCERTIFIED_STATEMENT", "ua_id", "CERTIFIED_BILL", "billing_id", "Uncertified"),
    # held work claimed again on a new claim (before 31-12-2026: certified straight from the hold)
    (UncertifiedHoldRelease, "CLAIM_BILL", "bill_id", "UNCERTIFIED_STATEMENT", "ua_id", "Held work claimed again"),
    (UncertifiedHoldRelease, "CERTIFIED_BILL", "bill_id", "UNCERTIFIED_STATEMENT", "ua_id", "Hold released"),
]

# A journal adjusts one bill named by (ref_bill_type, ref_bill_id) — not a foreign key.
# (child doc, type column, id column, {type value: parent doc}, meaning)
EXT_REF_LINKS = [
    ("JOURNAL_ENTRY", "ref_bill_type", "ref_bill_id",
     {"sale_bill": "SALE_BILL", "purchase_bill": "PURCHASE_BILL",
      "receipt_billing": "SALE_RECEIPT_BILLING"}, "Journal adjustment"),
]

# Association-table links: a child/parent pair connected through a bridge table,
# not a direct FK on either master. (assoc_model, left_doc, left_fk, right_doc, right_fk, kind, meaning)
# Direction is parent(right) → child(left) downstream: Certified Bill → Sales Invoice.
ASSOC_LINKS = [
    ("sale_bill_sources", "SALE_BILL", "sale_bill_id", "CERTIFIED_BILL", "certified_bill_id",
     "ASSOC", "Invoiced"),
]


def doc_projects(doc_type, row):
    return [getattr(row, c, None) for c in DOC_TYPES[doc_type]["projects"]]

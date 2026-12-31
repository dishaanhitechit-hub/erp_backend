"""
Safe historical posting for existing approved documents.

Posts all approved documents to the central accounting ledger in
dependency order, skipping already-posted documents.

Petty cash dockets are posted before journal entries so that DCLR
(Docket Clearing) is credited before bulk_docket JEs debit it.
Bulk_docket JEs redirect their CC lines to DCLR (expense was already
booked on the docket) and are posted like any other journal entry.
"""

import logging
from sqlalchemy import inspect as sa_inspect
from app.extensions import db
from app.models.accounting import AccountingLedger
from .posting_engine import post_document, PostingError
from .revenue_policy import revenue_at_certification

logger = logging.getLogger(__name__)


def _table_exists(table_name):
    """Check if a table exists in the current database."""
    try:
        return sa_inspect(db.engine).has_table(table_name)
    except Exception:
        return False

# Posting order: liabilities/receivables first, then settlements
# (source_type, model_name, table_name, status_col, date_col, doc_no_col)
_POSTING_ORDER = [
    # Dockets first — their DCLR Cr must exist before bulk_docket JEs debit it
    ("petty_cash_docket", "PettyCashDocketVoucher", "petty_cash_docket_voucher", "workflow_status", "voucher_date", "voucher_no"),
    ("journal_entry", "JournalEntryMaster", "journal_entry_master", "workflow_status", "entry_date", "voucher_no"),
    # GRN / GIN before purchase bills: a material bill clears the GRN accrual
    # (GRNC) that the GRN posts — the GRN must be costed first, never twice.
    ("grn", "GrnMaster", "grn_master", "workflow_status", "grn_date", "grn_no"),
    ("gin", "GinMaster", "gin_master", "workflow_status", "gin_date", "gin_no"),
    ("purchase_bill", "PurchaseBillMaster", "purchase_bill_master", "workflow_status", "processing_date", "purchase_bill_no"),
    ("sale_bill", "SaleBillMaster", "sale_bill_master", "workflow_status", "invoice_date", "sale_bill_no"),
    ("payment_voucher", "PaymentVoucherMaster", "payment_voucher_master", "workflow_status", "payment_date", "payment_vouch_no"),
    ("bill_payment", "BillPaymentReceiptMaster", "bill_payment_receipt_master", "workflow_status", "payment_date", "receipt_no"),
    ("advance_adjustment", "AdvanceAdjustmentMaster", "advance_adjustment_master", "workflow_status", "adjustment_date", "adjustment_no"),
    ("sale_receipt_billing", "SaleReceiptBillingMaster", "sale_receipt_billing", "workflow_status", "srb_date", "srb_no"),
    ("debit_note", "DebitNoteMaster", "debit_note_master", "workflow_status", "entry_date", "debit_note_no"),
    ("credit_note", "CreditNoteMaster", "credit_note_master", "workflow_status", "entry_date", "credit_note_no"),
    ("contra_entry", "ContraEntryMaster", "contra_entry_master", "workflow_status", "entry_date", "contra_entry_no"),
    # Billing module: same BillingMaster table, different mode values
    ("sale_claim_bill", "BillingMaster", "billing_master", "workflow_status", "billing_date", "erp_no"),
    ("sale_certified_bill", "BillingMaster", "billing_master", "workflow_status", "billing_date", "erp_no"),
    # Uncertified Statement (WIP reclassification)
    ("uncertified_statement", "UncertainAllocationMaster", "uncertain_allocation_master", "workflow_status", "ua_date", "ua_no"),
]


def _NO_GL_SOURCE_TYPES():
    """Source types that post nothing by policy (never 'pending')."""
    from .revenue_policy import REVENUE_RECOGNITION_EVENT
    if REVENUE_RECOGNITION_EVENT == "sale_invoice":
        return ("sale_certified_bill", "sale_claim_bill", "uncertified_statement")
    if REVENUE_RECOGNITION_EVENT == "certified_bill":
        return ("sale_claim_bill",)
    return ("sale_certified_bill",)


def _posts_nothing(source_type, doc):
    """Approved documents that have no accounts entry by rule."""
    if source_type in ("purchase_bill", "sale_bill"):
        return "proforma" in (doc.mode or "").lower()
    if source_type == "journal_entry":        # single entry: booked by its payment
        return not any(l.dr_cr == "Cr" for l in doc.lines)
    return False


def _get_model_class(model_name):
    """Import a model class by name."""
    if model_name == "PurchaseBillMaster":
        from app.models.purchaseBill import PurchaseBillMaster
        return PurchaseBillMaster
    elif model_name == "PaymentVoucherMaster":
        from app.models.paymentVoucher import PaymentVoucherMaster
        return PaymentVoucherMaster
    elif model_name == "BillPaymentReceiptMaster":
        from app.models.billPaymentReceipt import BillPaymentReceiptMaster
        return BillPaymentReceiptMaster
    elif model_name == "AdvanceAdjustmentMaster":
        from app.models.advanceAdjustment import AdvanceAdjustmentMaster
        return AdvanceAdjustmentMaster
    elif model_name == "SaleBillMaster":
        from app.models.saleBill import SaleBillMaster
        return SaleBillMaster
    elif model_name == "SaleReceiptBillingMaster":
        from app.models.saleReceiptBilling import SaleReceiptBillingMaster
        return SaleReceiptBillingMaster
    elif model_name == "JournalEntryMaster":
        from app.models.journalEntry import JournalEntryMaster
        return JournalEntryMaster
    elif model_name == "ContraEntryMaster":
        from app.models.contraEntry import ContraEntryMaster
        return ContraEntryMaster
    elif model_name == "DebitNoteMaster":
        from app.models.debitNote import DebitNoteMaster
        return DebitNoteMaster
    elif model_name == "CreditNoteMaster":
        from app.models.creditNote import CreditNoteMaster
        return CreditNoteMaster
    elif model_name == "PettyCashDocketVoucher":
        from app.models.pettyCashDocketVoucher import PettyCashDocketVoucher
        return PettyCashDocketVoucher
    elif model_name == "GrnMaster":
        from app.models.grnMaster import GrnMaster
        return GrnMaster
    elif model_name == "GinMaster":
        from app.models.ginMaster import GinMaster
        return GinMaster
    elif model_name == "BillingMaster":
        from app.models.billingMaster import BillingMaster
        return BillingMaster
    elif model_name == "UncertainAllocationMaster":
        from app.models.uncertainAllocation import UncertainAllocationMaster
        return UncertainAllocationMaster
    return None


def run_historical_posting(user_id, options=None):
    """
    Post all approved historical documents to the accounting ledger.
    Processes in dependency order with per-document error handling.
    """
    if not _table_exists("accounting_ledger"):
        return {"message": "accounting_ledger table does not exist. Please run the database migration first."}, 400
    if not _table_exists("accounting_ledger_lines"):
        return {"message": "accounting_ledger_lines table does not exist. Please run the database migration first."}, 400

    stock_table_ready = _table_exists("stock_ledger")

    options = options or {}
    dry_run = options.get("dry_run", False)
    batch_size = options.get("batch_size", 100)

    results = {
        "posted": {},
        "skipped": {},
        "errors": {},
        "warnings": {},
        "summary": {},
    }

    for source_type, model_name, table_name, status_col, date_col, doc_no_col in _POSTING_ORDER:
        if source_type in ("grn", "gin") and not stock_table_ready:
            results["skipped"][source_type] = 0
            results["errors"][source_type] = ["stock_ledger table not yet created — skipping GRN/GIN posting"]
            continue

        Model = _get_model_class(model_name)
        if not Model:
            results["errors"][source_type] = [f"Model {model_name} not found"]
            continue

        status_field = getattr(Model, status_col, None)
        if not status_field:
            results["errors"][source_type] = [f"No {status_col} field"]
            continue

        # Only approved, active documents
        try:
            q = Model.query.filter(status_field == "Approved")
            if hasattr(Model, "status"):
                q = q.filter(Model.status != "Deleted")

            # BillingMaster stores two source types under one table; filter by mode
            if source_type in ("sale_claim_bill", "sale_certified_bill") and hasattr(Model, "mode"):
                q = q.filter(Model.mode == source_type)

            date_field = getattr(Model, date_col, None)
            if date_field is not None:
                q = q.order_by(date_field.asc(), Model.id.asc())
            else:
                q = q.order_by(Model.id.asc())

            docs = q.all()
        except Exception as e:
            results["errors"][source_type] = [f"Query failed: {str(e)}"]
            db.session.rollback()
            continue

        posted_count = 0
        skipped_count = 0
        error_list = []
        warning_list = []

        for doc in docs:
            doc_no = getattr(doc, doc_no_col, None) or f"#{doc.id}"
            project = getattr(doc, "project_code", None) or "—"

            try:
                if dry_run:
                    # Check if already posted
                    existing = AccountingLedger.query.filter_by(
                        source_type=source_type,
                        source_id=doc.id,
                        is_reversal=False,
                        is_reversed=False,
                    ).first()
                    if existing:
                        skipped_count += 1
                    else:
                        posted_count += 1
                    continue

                if source_type in ("grn", "gin"):
                    try:
                        from .stock_posting_rules import post_grn_stock, post_gin_stock
                        if source_type == "grn":
                            post_grn_stock(doc.id, user_id=user_id)
                        else:
                            post_gin_stock(doc.id, user_id=user_id)
                    except Exception as stock_ex:
                        error_list.append({
                            "id": doc.id, "docNo": doc_no, "project": project,
                            "error": f"Stock posting failed: {stock_ex}",
                        })
                    # GRN/GIN may also have GL entries in perpetual mode —
                    # fall through to post_document() instead of skipping.

                existing = AccountingLedger.query.filter_by(
                    source_type=source_type,
                    source_id=doc.id,
                    is_reversal=False,
                    is_reversed=False,
                ).first()
                if existing:
                    skipped_count += 1
                    continue

                sp = db.session.begin_nested()
                try:
                    result = post_document(source_type, doc.id, user_id)
                except PostingError as pe:
                    sp.rollback()
                    error_list.append({"id": doc.id, "docNo": doc_no, "project": project, "error": str(pe)})
                    continue
                except Exception as ex:
                    sp.rollback()
                    error_list.append({"id": doc.id, "docNo": doc_no, "project": project, "error": str(ex)})
                    continue

                if result is None:
                    sp.rollback()
                    if source_type in ("grn", "gin"):
                        # GRN/GIN may legitimately have no GL entries (legacy mode)
                        # but their stock was already posted above — count as success.
                        posted_count += 1
                    elif source_type in _NO_GL_SOURCE_TYPES() or _posts_nothing(source_type, doc):
                        # No GL posting by policy: certified bills are an
                        # approval step; claims and uncertified statements
                        # post nothing while revenue is recognised at invoice.
                        posted_count += 1
                    else:
                        warning_list.append({"id": doc.id, "docNo": doc_no, "project": project, "reason": "Cannot post — no vendor/bank account linked or zero amount"})
                else:
                    sp.commit()
                    posted_count += 1

            except Exception as e:
                error_list.append({"id": doc.id, "docNo": doc_no, "project": project, "error": f"Unexpected: {str(e)}"})
                db.session.rollback()

        if not dry_run and posted_count > 0:
            db.session.commit()

        results["posted"][source_type] = posted_count
        results["skipped"][source_type] = skipped_count
        if error_list:
            results["errors"][source_type] = error_list
        if warning_list:
            results["warnings"][source_type] = warning_list

    total_posted = sum(results["posted"].values())
    total_skipped = sum(results["skipped"].values())
    total_errors = sum(len(v) if isinstance(v, list) else 0 for v in results["errors"].values())
    total_warnings = sum(len(v) if isinstance(v, list) else 0 for v in results["warnings"].values())

    results["summary"] = {
        "totalPosted": total_posted,
        "totalSkipped": total_skipped,
        "totalErrors": total_errors,
        "totalWarnings": total_warnings,
        "dryRun": dry_run,
    }

    return {"message": "Historical posting complete", "data": results}, 200


def get_posting_status():
    """Report how many documents are posted vs pending per source type."""
    if not _table_exists("accounting_ledger"):
        return {"message": "accounting_ledger table does not exist. Please run the database migration first."}, 400

    stock_table_ready = _table_exists("stock_ledger")
    status = {}

    for source_type, model_name, table_name, status_col, date_col, _doc_no_col in _POSTING_ORDER:
        if source_type in ("grn", "gin") and not stock_table_ready:
            continue

        Model = _get_model_class(model_name)
        if not Model:
            continue

        status_field = getattr(Model, status_col, None)
        if not status_field:
            continue

        try:
            # Approved documents
            approved_q = Model.query.filter(status_field == "Approved")
            if hasattr(Model, "status"):
                approved_q = approved_q.filter(Model.status != "Deleted")

            # BillingMaster stores two source types; filter by mode
            if source_type in ("sale_claim_bill", "sale_certified_bill") and hasattr(Model, "mode"):
                approved_q = approved_q.filter(Model.mode == source_type)

            total_approved = approved_q.count()

            # IDs of documents already posted
            posted_ids_q = db.session.query(AccountingLedger.source_id).filter(
                AccountingLedger.source_type == source_type,
                AccountingLedger.is_reversal.is_(False),
                AccountingLedger.is_reversed.is_(False),
            ).distinct()

            # posted   = actually in the ledger now
            # noPosting = approved but posts nothing BY DESIGN (claims,
            #             certified bills, uncertified statements; GINs and
            #             non-purchase GRNs under cost-on-receipt)
            # pending  = should be in the ledger but is not
            posted_count = approved_q.filter(Model.id.in_(posted_ids_q)).count()
            not_posted = approved_q.filter(~Model.id.in_(posted_ids_q))
            if source_type == "sale_claim_bill" and revenue_at_certification():
                # only a claim made from held work posts (it takes the hold off)
                from app.models.uncertainAllocation import UncertifiedHoldRelease
                pending_count = not_posted.filter(db.exists().where(db.and_(
                    UncertifiedHoldRelease.bill_id == Model.id, UncertifiedHoldRelease.qty > 0))).count()
            elif source_type in _NO_GL_SOURCE_TYPES():
                pending_count = 0
            elif source_type == "journal_entry":
                # single entry (Dr only) is booked by its payment, not by itself
                from app.models.journalEntry import JournalEntryLine
                pending_count = not_posted.filter(
                    db.exists().where(db.and_(JournalEntryLine.journal_id == Model.id,
                                              JournalEntryLine.dr_cr == "Cr"))).count()
            elif source_type in ("purchase_bill", "sale_bill"):
                # a proforma is not a tax invoice: nothing to post
                pending_count = not_posted.filter(
                    ~db.func.lower(db.func.coalesce(Model.mode, "")).contains("proforma")).count()
            elif source_type == "grn":
                # only purchase receipts with a received qty carry a cost — one
                # SQL count (no per-GRN item loading)
                from app.models.grnMaster import GrnItem
                from .perpetual_inventory_config import GRN_PURCHASE_CATEGORIES, GRN_TRANSFER_CATEGORIES
                from app.models.cc_code import CCCode
                cats = [c.lower() for c in GRN_PURCHASE_CATEGORIES]
                if CCCode.query.filter_by(cc_code="ITRC").first():
                    cats += [c.lower() for c in GRN_TRANSFER_CATEGORIES]   # site transfers post too
                pending_count = (
                    not_posted.filter(
                        db.func.lower(db.func.replace(db.func.trim(db.func.coalesce(Model.received_category, "")),
                                                      " ", "_")).in_(cats),
                        db.exists().where(db.and_(GrnItem.grn_id == Model.id,
                                                  GrnItem.current_received_qty > 0)),
                    ).count()
                )
            elif source_type == "gin":
                from .perpetual_inventory_config import material_cost_on_receipt
                pending_count = 0 if material_cost_on_receipt() else not_posted.count()
            else:
                pending_count = not_posted.count()

            status[source_type] = {
                "totalApproved": total_approved,
                "posted": posted_count,
                "pending": pending_count,
                "noPosting": total_approved - posted_count - pending_count,
            }
        except Exception as e:
            logger.error(f"Error getting status for {source_type}: {e}")
            db.session.rollback()
            continue

    return {"message": "OK", "data": status}, 200

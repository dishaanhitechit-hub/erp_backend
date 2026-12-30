"""
Perpetual Inventory Configuration
──────────────────────────────────
Controls when the system switches from "direct expense" model to
"perpetual inventory" model for GRN/GIN/PB accounting.

ACTIVATION:
  Set PERPETUAL_INVENTORY_ENABLED = True and PERPETUAL_CUTOFF_DATE to the
  go-live date (typically a financial-year start like 2027-04-01).

  - Transactions ON or AFTER the cutoff date use perpetual rules.
  - Transactions BEFORE the cutoff date use the legacy direct-expense rules.

SYSTEM CC CODES (must exist in cc_codes table before activation):
  - GRNC : GRN Clearing — temporary liability between GRN and Purchase Bill
  - SIH  : Stock-in-Hand — balance sheet asset (or use material CC's BS position)

WHAT CHANGES ON ACTIVATION:
  Legacy (before cutoff / when disabled):
    GRN GL  → no-op (None)
    GIN GL  → Dr CC / Cr same CC (nets to zero)
    PB GL   → Dr item.cc_code / Cr Vendor (direct expense)

  Perpetual (on or after cutoff):
    GRN GL  → Dr SIH (Stock-in-Hand asset) / Cr GRNC
    GIN GL  → Dr item.cc_code (PL Expense) / Cr SIH (reduce stock asset)
    PB GL   → Dr GRNC / Cr Vendor

CATEGORY-AWARE RULES (apply regardless of perpetual flag):
  These fix existing bugs where non-purchase categories are treated as purchases.

  GIN categories:
    Project_Consumption   → expense (Dr Expense CC / Cr Stock CC)
    Return_to_Vendor      → Dr Vendor / Cr Stock CC (reversal of purchase)
    Site_Transfer_Order   → stock-to-stock (no P&L impact)
    Return_to_Customer    → Dr Customer / Cr Stock CC
    Returnable_Inventory  → Dr Returnable Asset CC / Cr Stock CC
    Loan_to_Others        → Dr Loan Asset CC / Cr Stock CC
    Chargeable_to_Vendor  → Dr Vendor / Cr Stock CC

  GRN categories:
    Purchases_Order       → normal stock-in at PO rate
    With_Out_Purchases_Order → stock-in at entered rate (no PO)
    Site_Transfer_Order   → stock-in (transfer from another project, no vendor)
    Customer_Supply_Order → stock-in at zero cost (customer-provided material)
    Returnable_Inventory  → stock-in at zero cost (borrowed, goes back)
    Loan_Return           → stock-in (returned from borrower)

  PB categories (via BRR.order_category):
    Purchases_Order       → Dr GRNC (perpetual) or Dr CC (legacy) / Cr Vendor
    Site_Transfer_Order   → NO PB posting (internal movement, no vendor payable)
    Customer_Supply_Order → NO PB posting (customer provided, no vendor payable)
"""

from datetime import date


# ─── MASTER SWITCH ────────────────────────────────────────────────
# Set to True when legacy data upload is confirmed and system is
# ready to go live with perpetual inventory accounting.
PERPETUAL_INVENTORY_ENABLED = True

# Transactions on or after this date use perpetual rules.
# All historical data will also use perpetual rules (cutoff = epoch start).
PERPETUAL_CUTOFF_DATE = date(2000, 1, 1)


# ─── SYSTEM CC CODES ─────────────────────────────────────────────
# GRN Clearing account — temporary liability between GRN receipt and PB payment.
# Must exist in cc_codes before perpetual is enabled.
GRNC_CC_CODE = "GRNC"

# Stock-in-Hand asset account — holds the value of material in warehouse.
# GRN Dr / GIN Cr. Net balance = current stock value on Balance Sheet.
# Must exist in cc_codes before perpetual is enabled.
SIH_CC_CODE = "STIH"


# ─── GIN CATEGORIES ──────────────────────────────────────────────
# Only Project_Consumption is a P&L expense.
# All others are stock movements (BS-to-BS) or reversals.
GIN_EXPENSE_CATEGORIES = {"Project_Consumption"}

GIN_VENDOR_RETURN_CATEGORIES = {"Return_to_Vendor", "Chargeable_to_Vendor"}

GIN_STOCK_TRANSFER_CATEGORIES = {"Site_Transfer_Order"}

GIN_ASSET_MOVEMENT_CATEGORIES = {"Returnable_Inventory", "Loan_to_Others"}

GIN_CUSTOMER_RETURN_CATEGORIES = {"Return_to_Customer"}


# ─── GRN CATEGORIES ──────────────────────────────────────────────
GRN_PURCHASE_CATEGORIES = {"Purchases_Order", "With_Out_Purchases_Order"}

GRN_TRANSFER_CATEGORIES = {"Site_Transfer_Order"}

GRN_CUSTOMER_SUPPLY_CATEGORIES = {"Customer_Supply_Order"}

GRN_RETURNABLE_CATEGORIES = {"Returnable_Inventory", "Loan_Return"}

# Material that is not ours and has no cost in the accounts: quantity only
GRN_NOT_OUR_COST_CATEGORIES = GRN_CUSTOMER_SUPPLY_CATEGORIES | {"Returnable_Inventory"}


# ─── PB CATEGORIES THAT SHOULD NOT POST ──────────────────────────
# Site transfers and customer supply should NOT create vendor payable
PB_NO_VENDOR_PAYABLE_CATEGORIES = {"Site_Transfer_Order", "Customer_Supply_Order"}


# ─── MATERIAL COSTING MODEL ───────────────────────────────────────
# "on_receipt" (construction / site-delivery model — CURRENT):
#   Material delivered to a project site is charged to that project's cost
#   when it is received.
#     GRN  → Dr item material CC (P&L; a fixed-asset item CC is capitalised)
#            / Cr GRNC  (accrual: goods received, bill not yet booked)
#     PB   → Dr GRNC (clears the accrual) [+/- price variance] / Cr Vendor
#     GIN  → Project_Consumption: no GL (already costed at receipt);
#            vendor returns reverse the cost (Dr Vendor / Cr item CC)
#   Unused material at site is brought back as CLOSING STOCK by the reports
#   (closing_stock.py): valued from the stock ledger, shown as a current
#   asset in the Balance Sheet and deducted from cost in the P&L
#   (consumed = opening stock + received − closing stock). No posting.
#
# "on_issue" (perpetual inventory — stores with GIN discipline):
#     GRN  → Dr STIH / Cr GRNC;  GIN → Dr item CC / Cr STIH
#   Only correct when every consumption is recorded as a GIN. Live data had
#   470 approved GRNs and 1 GIN, so on_issue left ~all material cost on the
#   Balance Sheet and P&L showed almost no material expense.
MATERIAL_COSTING = "on_receipt"


def material_cost_on_receipt():
    return MATERIAL_COSTING == "on_receipt"


def normalise_category(cat):
    """'Purchases Order' / 'purchases_order ' → 'Purchases_Order'."""
    c = (cat or "").strip().replace(" ", "_")
    for known in (GRN_PURCHASE_CATEGORIES | GRN_TRANSFER_CATEGORIES
                  | GRN_CUSTOMER_SUPPLY_CATEGORIES | GRN_RETURNABLE_CATEGORIES):
        if c.lower() == known.lower():
            return known
    return c


# ─── HELPERS ──────────────────────────────────────────────────────

def is_perpetual_active(transaction_date):
    """Check if perpetual inventory rules apply for a given transaction date."""
    if not PERPETUAL_INVENTORY_ENABLED:
        return False
    if PERPETUAL_CUTOFF_DATE is None:
        return False
    if isinstance(transaction_date, date):
        return transaction_date >= PERPETUAL_CUTOFF_DATE
    return False

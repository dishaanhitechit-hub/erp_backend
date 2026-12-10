"""
Revenue recognition policy for the sales cycle.

  Sale Order → Claim Bill(s) → Certified Bill → Uncertified Statement
             → Sale Invoice → Receipt

REVENUE_RECOGNITION_EVENT = "certified_bill"   (current policy)
  Claim Bill            → no GL posting (a claim is not accepted work)
  Certified Bill        → Dr UWIP (unbilled revenue, asset)
                          / Cr revenue CCs (certified value, excl. GST)
  Uncertified Statement → Dr SAMD / SNBQ / SUSW / SFWN (held amounts, asset)
                          / Cr UNCERTIFIED_REVENUE_CC (income "Uncertified
                          Sale") at qty × rate; over-billing / calculation
                          mistakes are not revenue and post nothing.
                          Needs the income CC to exist; without it the
                          statement posts nothing (Accounting Health says so).
  Sale Invoice          → Dr Customer / Cr UWIP (rows from a certified bill)
                          or Cr revenue CC (rows with no certified bill)
                          + Cr GST output
  Receipt (SRB)         → Dr Bank / Cr Customer (settlement only)
  Credit Note           → Dr revenue CCs + GST / Cr Customer

  UWIP balance = certified but not yet invoiced.
  A certified bill line can be in only ONE active uncertified statement, so
  a hold is never counted twice (change it by reback + edit).

REVENUE_RECOGNITION_EVENT = "sale_invoice"
  Claim / Certified / Uncertified → no posting; Sale Invoice → Cr revenue.

REVENUE_RECOGNITION_EVENT = "claim_bill"      (oldest policy, legacy data only)

Switching policy never re-books what is in the ledger; re-post after a switch.
"""

REVENUE_RECOGNITION_EVENT = "certified_bill"

# Income account credited by uncertified-statement holds (P&L: Revenue ›
# Uncertified Sale). Create it in the CC master; see ACCOUNTING_FIXES.md.
UNCERTIFIED_REVENUE_CC = "USRV"

# Uncertified statement field → held-amount CC (asset)
UA_HOLD_FIELDS = {
    "certified_hold_amendment_pending": "SAMD",
    "non_boq_items_rate":               "SNBQ",
    "hold_work":                        "SUSW",
    "hold_for_full_work_not_completed": "SFWN",
}


def revenue_at_invoice():
    return REVENUE_RECOGNITION_EVENT == "sale_invoice"


def revenue_at_certification():
    return REVENUE_RECOGNITION_EVENT == "certified_bill"

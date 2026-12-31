"""
Revenue recognition policy for the sales cycle.

  Sale Order → Claim Bill(s) → Certified Bill → Uncertified Statement
             → Sale Invoice → Receipt

REVENUE_RECOGNITION_EVENT = "certified_bill"   (current policy)
  Claim Bill            → no GL posting (a claim is not accepted work), except one
                          made FROM a statement's holds: Dr hold CC / Cr UHLD.
                          The work is no longer held, it waits for the client like
                          any claim and is revenue again when he certifies it.
  Certified Bill        → Dr UWIP (unbilled revenue, asset)
                          / Cr revenue CCs (certified value, excl. GST)
  Uncertified Statement → Dr UHLD (uncertified work held, asset)
                          / Cr SAMD / SNBQ / SUSW / SFWN (each hold on its own
                          CC, P&L: Revenue › Uncertified Sale) at qty × rate;
                          over-billing / calculation mistakes post nothing.
  Certified Bill raised straight FROM the holds (only before 31-12-2026)
                          releases them itself: Dr hold CC / Cr UHLD.
  Sale Invoice          → Dr Customer / Cr UWIP (rows from a certified bill)
                          or Cr revenue CC (rows with no certified bill)
                          + Cr GST output
  Receipt (SRB)         → Dr Bank / Cr Customer (settlement only)
  Credit Note           → Dr revenue CCs + GST / Cr Customer

  UWIP = certified but not yet invoiced.
  UHLD = uncertified holds not yet claimed again.
  A claim line can be in only ONE active uncertified statement, and what the
  statement explains can not be certified on that claim any more, so held work
  is never counted twice (change it by reback + edit).

REVENUE_RECOGNITION_EVENT = "sale_invoice"
  Claim / Certified / Uncertified → no posting; Sale Invoice → Cr revenue.

REVENUE_RECOGNITION_EVENT = "claim_bill"      (oldest policy, legacy data only)

Switching policy never re-books what is in the ledger; re-post after a switch.
"""

REVENUE_RECOGNITION_EVENT = "certified_bill"

# Asset holding uncertified-statement holds until they are claimed again
UNCERTIFIED_HELD_CC = "UHLD"

# Uncertified statement field → held-revenue CC (P&L: Revenue › Uncertified Sale)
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

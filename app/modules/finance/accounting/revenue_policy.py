"""
Revenue recognition policy for the sales cycle.

  Sale Order → Claim Bill(s) → Certified Bill → Uncertified Statement
             → Sale Invoice → Receipt

REVENUE_RECOGNITION_EVENT = "sale_invoice"   (current policy)
  Claim Bill            → no GL posting (a submitted claim is not revenue)
  Certified Bill        → no GL posting (approval step)
  Uncertified Statement → no GL posting (the uncertified part was never
                          recognised, so there is nothing to reclassify)
  Sale Invoice          → Dr Customer / Cr revenue CCs (invoice rows) + Cr GST
  Receipt (SRB)         → Dr Bank / Cr Customer (settlement only)
  Credit Note           → Dr revenue CCs + GST / Cr Customer

REVENUE_RECOGNITION_EVENT = "claim_bill"      (previous policy)
  Claim Bill  → Dr UWIP / Cr revenue CCs (full claimed amount)
  US          → Dr hold CCs / Cr UWIP
  Sale Invoice→ Dr Customer / Cr UWIP + Cr GST

Switching policy never re-books what is already in the ledger. A Sale
Invoice raised against a claim that was posted under the claim-bill policy
still clears UWIP for that claim (so its revenue is not counted twice);
only claims with no revenue posting are recognised at the invoice.
"""

REVENUE_RECOGNITION_EVENT = "sale_invoice"


def revenue_at_invoice():
    return REVENUE_RECOGNITION_EVENT == "sale_invoice"

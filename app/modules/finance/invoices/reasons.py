"""
Why a debit / credit note is made, and what each reason may do in the accounts.

A note changes what the invoice was FOR, so it goes back to the accounts of that invoice. The reason
decides how free the line is. A credit note changes the sale, so it stays on the invoice's own CC.
The exception is what the customer supplied and charges us for (CN-20, CN-21): that is our cost, the
sale stays as it is. What the client deducts for any other cause is a journal (ADFR):

  account  INVOICE   only a CC of the invoice (rate, quantity, damage, return, correction)
           ANY_PL    a CC of the invoice, or another Profit & Loss CC: where the recovered cost was
                     booked (diesel, labour, plant …). Never a Balance Sheet CC.
           COST      only a cost CC of the Profit & Loss, never the sale: Dr cost / Cr client. (Material
                     received as Customer Supply enters stock at no cost, so it is not counted twice.)
  gst      RATE      starts at the invoice's rate; 0 = the tax stays as it is
           ZERO      starts at 0; the invoice's rate can be chosen
           NEVER     always 0: a penalty is not a supply, and the customer's supply does not change the
                     GST of our own invoice
           (any other rate is refused: the tax follows the invoice)

FITS: a reason that makes sense for material only, or for service / work only, is offered and accepted
only on such an invoice (service.nature_of). Every other reason, and an invoice of unknown or mixed
nature, is left alone: a reason is never hidden on a guess.

TDS, retention, advances and payments made for somebody are no change of the sale or the cost. As a
note they would lower P&L and GST, so they are commented out below: each one is a CC of its own, used
in a journal on the invoice. NOT_A_NOTE is what an older note with such a code is told.
"""
INVOICE, ANY_PL, COST = "invoice", "any", "cost"
RATE, ZERO, NEVER = "rate", "zero", "never"

_FIX = (INVOICE, RATE)
_RECOVER = (ANY_PL, ZERO)
_PENALTY = (ANY_PL, NEVER)
_SUPPLIED = (COST, NEVER)

RULES = {
    "purchase": {
        "DN-01": ("Material Shortage", *_FIX),
        "DN-02": ("Material Damage", *_FIX),
        "DN-03": ("Excess Material Consumption", *_RECOVER),
        "DN-04": ("Material Return", *_FIX),
        "DN-05": ("Price Difference", *_FIX),
        "DN-06": ("Quantity Difference", *_FIX),
        "DN-07": ("Labour Recovery", *_RECOVER),
        "DN-08": ("Equipment / Machinery Recovery", *_RECOVER),
        "DN-09": ("Fuel / Diesel Recovery", *_RECOVER),
        "DN-10": ("Tools & Tackles Recovery", *_RECOVER),
        "DN-11": ("Accommodation Recovery", *_RECOVER),
        "DN-12": ("Transportation Recovery", *_RECOVER),
        "DN-13": ("Electricity / Water Recovery", *_RECOVER),
        "DN-14": ("Safety Violation Recovery", *_PENALTY),
        "DN-15": ("Quality Failure Recovery", *_FIX),
        "DN-16": ("Rework Cost Recovery", *_RECOVER),
        "DN-17": ("Delay / LD Recovery", *_PENALTY),
        # Not reasons, they are accounts (CC) for a journal on the invoice:
        # "DN-18": ("Statutory Deduction", ...),              CC TDSP (TDS), STDP (PF, ESI, labour cess)
        # "DN-19": ("Advance Adjustment", ...),               Advance Adjustment (CC CAAV)
        # "DN-20": ("Mobilization Recovery", ...),            Advance Adjustment (CC CAAV)
        "DN-21": ("Site Damage Recovery", *_RECOVER),
        "DN-22": ("Theft / Loss Recovery", *_RECOVER),
        # "DN-23": ("Retention Adjustment", ...),             CC PHFR
        # "DN-24": ("Excess Payment Recovery", ...),          Advance Adjustment (CC CAAV)
        "DN-25": ("Other Expense Recovery", *_RECOVER),
        # "DN-26": ("Payment Made on Behalf of Party", ...),  CC PMBP, or the party that was paid
    },
    "sale": {
        "CN-01": ("Rate Difference", *_FIX),
        "CN-02": ("Quantity Difference", *_FIX),
        "CN-03": ("Overbilling Correction", *_FIX),
        "CN-04": ("Work Deduction", *_FIX),
        "CN-05": ("Material Return", *_FIX),
        "CN-06": ("Material Rate Adjustment", *_FIX),
        "CN-07": ("Discount / Rebate", *_FIX),
        "CN-08": ("Defect / Quality Deduction", *_FIX),
        # Not reasons, they are accounts (CC) for a journal on the invoice:
        # "CN-09": ("Penalty / LD Adjustment", ...),          CC ADFR
        # "CN-10": ("Mobilization Advance Adjustment", ...),  Sale Receipt Billing
        # "CN-11": ("Retention Adjustment", ...),             CC RTND
        # "CN-12": ("GST / Tax Correction", ...),             full credit note + the right invoice
        "CN-13": ("Duplicate Invoice Cancellation", *_FIX),
        "CN-14": ("Invoice Correction", *_FIX),
        "CN-15": ("Final Bill Adjustment", *_FIX),
        "CN-16": ("Claim Settlement", INVOICE, ZERO),
        # "CN-17": ("Subcontractor Recovery", ...),           CC ADFR
        "CN-18": ("Other Commercial Adjustment", INVOICE, ZERO),
        # "CN-19": ("Payment Made on Behalf of us", ...),     CC ARTH, or the vendor that was paid
        "CN-20": ("Chargeable Materials Supply by Customer", *_SUPPLIED),
        "CN-21": ("Chargeable Service by Customer", *_SUPPLIED),
    },
}

MATERIAL_RETURN = "DN-04"
MATERIAL, SERVICE = "material", "service"
FITS = {
    "DN-01": MATERIAL, "DN-02": MATERIAL, "DN-04": MATERIAL,                       # shortage, damage, return
    "DN-03": SERVICE, "DN-07": SERVICE, "DN-11": SERVICE, "DN-16": SERVICE,        # excess use, labour, stay, rework
    "CN-05": MATERIAL,                                                             # return
    "CN-04": SERVICE,                                                              # work deduction
}


def misfit(code, nature):
    """What the reason is for, when that is not what the invoice is about; else None."""
    only = FITS.get(code)
    return only if only and nature and only != nature else None


_ADVANCE = "Settle the vendor's advance with Advance Adjustment"
NOT_A_NOTE = {
    "purchase": {
        "DN-18": ("Statutory Deduction", "Make a journal on the purchase invoice: Dr vendor / Cr TDSP for TDS, "
                  "STDP for PF, ESI or labour cess"),
        "DN-19": ("Advance Adjustment", _ADVANCE),
        "DN-20": ("Mobilization Recovery", _ADVANCE),
        "DN-23": ("Retention Adjustment", "Make a journal on the purchase invoice: Dr vendor / Cr PHFR"),
        "DN-24": ("Excess Payment Recovery", _ADVANCE),
        "DN-26": ("Payment Made on Behalf of Party",
                  "Make a journal on the purchase invoice: Dr vendor / Cr PMBP (or the party that was paid)"),
    },
    "sale": {
        "CN-09": ("Penalty / LD Adjustment", "Make a journal on the sale invoice: Dr ADFR / Cr client"),
        "CN-10": ("Mobilization Advance Adjustment", "Bring the client's money on the invoice with Sale Receipt Billing"),
        "CN-11": ("Retention Adjustment", "Make a journal on the sale invoice: Dr RTND / Cr client"),
        "CN-12": ("GST / Tax Correction", "Cancel the wrong invoice with a full credit note (Invoice Correction) "
                                          "and raise the right invoice"),
        "CN-17": ("Subcontractor Recovery", "Make a journal on the sale invoice: Dr ADFR / Cr client"),
        "CN-19": ("Payment Made on Behalf of us",
                  "Make a journal on the sale invoice: Dr the vendor that was paid (or ARTH) / Cr client"),
    },
}


def reason_rows(kind):
    """What the form needs: the reasons to choose from, and the old ones with what to make instead."""
    return ([{"code": c, "name": n, "account": a, "gst": g, "instead": None, "only": FITS.get(c)} for c, (n, a, g) in RULES[kind].items()]
            + [{"code": c, "name": n, "account": INVOICE, "gst": ZERO, "instead": w, "only": None} for c, (n, w) in NOT_A_NOTE[kind].items()])

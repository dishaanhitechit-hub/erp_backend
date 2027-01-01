"""Why a debit / credit note is made. A reason is not an account: each note line also
carries a CC of CC master, which is what the accounts are posted to."""

DEBIT_REASONS = (
    ("DN-01", "Material Shortage"), ("DN-02", "Material Damage"), ("DN-03", "Excess Material Consumption"),
    ("DN-04", "Material Return"), ("DN-05", "Price Difference"), ("DN-06", "Quantity Difference"),
    ("DN-07", "Labour Recovery"), ("DN-08", "Equipment / Machinery Recovery"), ("DN-09", "Fuel / Diesel Recovery"),
    ("DN-10", "Tools & Tackles Recovery"), ("DN-11", "Accommodation Recovery"), ("DN-12", "Transportation Recovery"),
    ("DN-13", "Electricity / Water Recovery"), ("DN-14", "Safety Violation Recovery"),
    ("DN-15", "Quality Failure Recovery"), ("DN-16", "Rework Cost Recovery"), ("DN-17", "Delay / LD Recovery"),
    ("DN-18", "Statutory Deduction"), ("DN-19", "Advance Adjustment"), ("DN-20", "Mobilization Recovery"),
    ("DN-21", "Site Damage Recovery"), ("DN-22", "Theft / Loss Recovery"), ("DN-23", "Retention Adjustment"),
    ("DN-24", "Excess Payment Recovery"), ("DN-25", "Other Expense Recovery"),
    ("DN-26", "Payment Made on Behalf of Party"),
)
CREDIT_REASONS = (
    ("CN-01", "Rate Difference"), ("CN-02", "Quantity Difference"), ("CN-03", "Overbilling Correction"),
    ("CN-04", "Work Deduction"), ("CN-05", "Material Return"), ("CN-06", "Material Rate Adjustment"),
    ("CN-07", "Discount / Rebate"), ("CN-08", "Defect / Quality Deduction"), ("CN-09", "Penalty / LD Adjustment"),
    ("CN-10", "Mobilization Advance Adjustment"), ("CN-11", "Retention Adjustment"), ("CN-12", "GST / Tax Correction"),
    ("CN-13", "Duplicate Invoice Cancellation"), ("CN-14", "Invoice Correction"), ("CN-15", "Final Bill Adjustment"),
    ("CN-16", "Claim Settlement"), ("CN-17", "Subcontractor Recovery"), ("CN-18", "Other Commercial Adjustment"),
    ("CN-19", "Payment Made on Behalf of us"),
)
REASONS = {"purchase": dict(DEBIT_REASONS), "sale": dict(CREDIT_REASONS)}

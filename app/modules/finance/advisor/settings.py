"""Limits of the Financial Advisor: defaults here, changes by an admin in app_setting "financial_advisor"."""
from app.extensions import db
from app.models.issueTracker import AppSetting

KEY = "financial_advisor"

# name: (default, lowest, highest, group, text for the settings screen)
FIELDS = {
    "price_rise_percent": (15, 1, 500, "Purchase price", "Alert when the rate is higher than before by (%)"),
    "price_critical_percent": (30, 1, 1000, "Purchase price", "Critical from (%)"),
    "price_min_extra": (10000, 0, 10**9, "Purchase price", "Only when it costs extra, at least (₹)"),
    "stock_change_percent": (25, 1, 1000, "Stock cost", "Alert when the cost of received stock changes by (%)"),
    "stock_min_amount": (25000, 0, 10**9, "Stock cost", "Only when it matters, at least (₹)"),
    "credit_days": (30, 0, 365, "Payments", "A vendor bill is due after (days)"),
    "cash_days": (15, 1, 90, "Payments", "Look ahead for bills to pay (days)"),
    "overdue_high_days": (30, 1, 365, "Payments", "Overdue alert when late by more than (days)"),
    "overdue_min": (50000, 0, 10**9, "Payments", "Only overdue amounts of at least (₹)"),
    "overdue_critical_amount": (500000, 0, 10**10, "Payments", "Overdue is critical from (₹)"),
    "payment_times": (5, 2, 100, "Unusual entries", "Payment is unusual at this many times the vendor's normal"),
    "payment_min": (500000, 0, 10**10, "Unusual entries", "Only payments of at least (₹)"),
    "duplicate_days": (3, 0, 30, "Unusual entries", "Same payment again within (days)"),
    "expense_times": (2, 1, 100, "Unusual entries", "Expense is unusual at this many times its monthly average"),
    "expense_min_extra": (100000, 0, 10**10, "Unusual entries", "Only when it is more by at least (₹)"),
    "loss_critical_amount": (1000000, 0, 10**11, "Profit", "Project loss is critical from (₹)"),
    "loss_min": (100000, 0, 10**11, "Profit", "Project loss alert from (₹)"),
    "margin_drop_points": (10, 1, 100, "Profit", "Alert when the profit margin falls by (points)"),
    "loan_days": (90, 1, 3650, "Loans", "Loan between projects is old after (days)"),
    "ai_enabled": (1, 0, 1, "AI advice", "AI advice on (1) or off (0)"),
    "ai_hour": (8, 0, 23, "AI advice", "Daily analysis from (hour, 0 to 23)"),
    "ai_gap_hours": (4, 1, 72, "AI advice", "For new critical alerts, analyse again after (hours)"),
    "ai_daily_tokens": (20000, 0, 10**7, "AI advice", "Most tokens per day for this advice"),
    "ai_monthly_tokens": (300000, 0, 10**8, "AI advice", "Most tokens per month for this advice"),
    "ai_total_monthly_tokens": (3000000, 0, 10**9, "AI advice", "Most tokens per month, Ask AI included"),
}


def load():
    row = AppSetting.query.get(KEY)
    saved = row.value if row and isinstance(row.value, dict) else {}
    return {name: saved.get(name, f[0]) for name, f in FIELDS.items()}


def save(changes, user_id):
    """Save the sent values; ValueError says what is wrong."""
    if not isinstance(changes, dict) or not changes:
        raise ValueError("Nothing to save")
    values = load()
    for name, value in changes.items():
        if name not in FIELDS:
            raise ValueError(f"Unknown setting: {name}")
        _, low, high, _, text = FIELDS[name]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
            raise ValueError(f"{text}: please enter a number from {low} to {high}")
        values[name] = value
    if values["price_critical_percent"] < values["price_rise_percent"]:
        raise ValueError("The critical price rise cannot be lower than the alert price rise")
    row = AppSetting.query.get(KEY) or AppSetting(key=KEY)
    row.value, row.updated_by = values, user_id
    db.session.add(row)
    db.session.commit()
    return values


def describe():
    values = load()
    return [{"name": n, "value": values[n], "default": f[0], "min": f[1], "max": f[2], "group": f[3], "label": f[4]} for n, f in FIELDS.items()]

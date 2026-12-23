"""Ready-made goal lists. Targets are left for HR; weights add up to 100."""


def _g(area, measure, unit, weight, source="manual", lower=False):
    return {"area": area, "measure": measure, "unit": unit, "weight": weight, "source": source, "lower_is_better": lower}


TEMPLATES = [
    {"key": "project", "name": "Project Manager / Site In-charge", "goals": [
        _g("Billing", "Value billed to the customer", "₹", 30, "billing"),
        _g("Collection", "Share of billed amount received", "%", 25, "collection_pct"),
        _g("Profitability", "Net profit % of the project", "%", 25, "profit_pct"),
        _g("Site expenses", "Petty cash spent within limit", "₹", 10, "petty_cash", True),
        _g("Timely claims", "Bills claimed within the month of work", "%", 10),
    ]},
    {"key": "finance", "name": "Accounts & Finance", "goals": [
        _g("Collection", "Share of billed amount received", "%", 30, "collection_pct"),
        _g("Customer dues", "Dues pending at year end", "₹", 25, "receivables", True),
        _g("Statutory payments", "GST, TDS, PF and ESI paid on time", "%", 25),
        _g("Month closing", "Days taken to close monthly accounts", "Days", 20, "manual", True),
    ]},
    {"key": "business", "name": "Business Development", "goals": [
        _g("New orders", "Value of new orders won", "₹", 50, "orders"),
        _g("Bid success", "Tenders won out of tenders submitted", "%", 30),
        _g("Collection", "Money collected from customers", "₹", 20, "collection"),
    ]},
    {"key": "purchase", "name": "Purchase / Procurement", "goals": [
        _g("Cost saving", "Saving against the budget rate", "%", 40),
        _g("Purchase value", "Purchase bills within the yearly budget", "₹", 30, "purchases", True),
        _g("Credit period", "Average credit days from vendors", "Days", 30),
    ]},
    {"key": "management", "name": "Management / Head of Department", "goals": [
        _g("Billing", "Value billed to customers", "₹", 30, "billing"),
        _g("Net profit", "Net profit of the year", "₹", 40, "net_profit"),
        _g("New orders", "Value of new orders won", "₹", 30, "orders"),
    ]},
]

"""
Balance Sheet in the approved format (report/balance-sheet page), built from
the CENTRAL ACCOUNTING LEDGER.

Response shape (unchanged contract with BalanceSheetTable / exports):
  { equityAndLiabilities: { A_capitalAccount, B_nonCurrentLiability,
                            C_currentLiabilities, grandTotal },
    assets:               { A_nonCurrentAssets, B_currentAssets, grandTotal },
    difference, filters }

Every ledger balance lands in exactly one slot:
  • real CC accounts      → by their Balance-Sheet sub-group (master data),
                            so a new CC appears in the right place by itself
  • P&L accounts          → once, as Reserves & Surplus (Profit & Loss A/c)
  • vendors / customers   → creditors, debtors, advances by sign and type
  • bank / cash           → bank accounts, cash in hand; overdrawn → borrowings
  • GST input vs output   → net payable or net excess input credit
So Assets − (Equity + Liabilities) is 0 whenever the ledger balances.

Balances are cumulative up to toDate (a balance sheet is a position on a
date); fromDate is not applied.
"""

from collections import defaultdict
from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, case

from app.extensions import db
from app.response import res
from app.models.accounting import AccountingLedger, AccountingLedgerLine
from app.models.bankCash import BankCash
from app.models.category_group import GroupMaster, SubGroupMaster
from app.models.cc_code import CCCode
from app.models.vendor import Vendor


def _parse_date(val):
    if not val:
        return None
    try:
        return datetime.strptime(str(val).strip(), "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def _r(v):
    return float(Decimal(v).quantize(Decimal("0.01")))


# Sub-group name (leaf, else parent) → slot.  Matching is case-insensitive.
_ASSET_SLOTS = [
    (("fixed asset", "capital work", "accumulated depreciation", "non-current asset"), "A1"),
    (("long-term deposit", "other investment", "investment"), "A2"),
    (("other non-current",), "A5"),
    (("stock", "inventory", "unbilled revenue", "work-in-progress"), "B1"),
    (("sundry debtor", "trade receivable"), "B3"),
    (("retention",), "B8_CART"),
    (("loans & advances", "employee advance", "supplier advance", "subcontractor advance", "advance"), "B4"),
    (("tds receivable",), "B6"),
    (("gst input",), "GST"),
    (("bank account",), "BANK"),
    (("cash-in-hand", "cash in hand"), "CASH"),
]
_LIAB_SLOTS = [
    (("share capital", "partners' capital", "owner's equity", "capital account", "drawings"), "EQ_CAPITAL"),
    (("reserve", "retained", "securities premium", "revaluation", "profit / loss", "profit & loss"), "EQ_RESERVE"),
    (("secured loans",), "B1_1"),
    (("unsecured loans", "loans & borrowings"), "B1_3"),
    (("bank overdraft",), "C3"),
    (("lease", "other long-term", "employee benefits", "long-term liabilit"), "B3_NCTL"),
    (("other provisions",), "B4_NCTP"),
    (("gst payable",), "GST"),
    (("tds payable", "pf payable", "esic payable", "duties & taxes"), "C1"),
    (("sundry creditor", "trade payable", "subcontractor payable"), "C2"),
    (("provision",), "C4"),
]
# Code-level overrides where the sub-group is generic
_CODE_SLOTS = {"CAAV": "B4"}


def _slot(names, table, default):
    for name in names:
        n = (name or "").lower()
        if not n:
            continue
        for keys, slot in table:
            if any(k in n for k in keys):
                return slot
    return default


def _balances(project_code, to_date):
    """{(account_type, id): Dr-Cr} cumulative to to_date, active postings only."""
    net = func.sum(case((AccountingLedgerLine.dr_cr == "Dr", AccountingLedgerLine.amount),
                        else_=-AccountingLedgerLine.amount))
    q = (db.session.query(AccountingLedgerLine.account_type, AccountingLedgerLine.cc_id,
                          AccountingLedgerLine.vendor_id, AccountingLedgerLine.bank_cash_id, net)
         .join(AccountingLedger, AccountingLedgerLine.posting_id == AccountingLedger.id)
         .filter(AccountingLedger.is_reversal.is_(False), AccountingLedger.is_reversed.is_(False)))
    if project_code:
        q = q.filter(AccountingLedger.project_code == project_code)
    if to_date:
        q = q.filter(AccountingLedger.posting_date <= to_date)
    q = q.group_by(AccountingLedgerLine.account_type, AccountingLedgerLine.cc_id,
                   AccountingLedgerLine.vendor_id, AccountingLedgerLine.bank_cash_id)
    out = {}
    for t, cc_id, v_id, b_id, amt in q.all():
        key = (t, cc_id if t == "CC" else v_id if t == "Vendor" else b_id)
        out[key] = out.get(key, Decimal("0")) + Decimal(str(amt or 0))
    return out


def _items(bucket):
    return [{"code": c, "label": l, "value": _r(v)} for c, l, v in bucket if v]


def _sum(bucket):
    return sum((v for _, _, v in bucket), Decimal("0"))


def get_balance_sheet(args):
    try:
        project_code = args.get("projectCode") or args.get("project_code") or None
        to_date = _parse_date(args.get("toDate") or args.get("to_date") or args.get("as_of_date"))
        from_date = _parse_date(args.get("fromDate") or args.get("from_date"))

        bal = _balances(project_code, to_date)

        groups = {g.id: g for g in GroupMaster.query.all()}
        sgs = {s.id: s for s in SubGroupMaster.query.all()}
        cc_ids = [k[1] for k in bal if k[0] == "CC" and k[1]]
        ccs = {c.id: c for c in CCCode.query.filter(CCCode.id.in_(cc_ids)).all()} if cc_ids else {}

        A = defaultdict(list)   # asset slot → [(code, label, value>0 = asset)]
        L = defaultdict(list)   # liability slot → [(code, label, value>0 = liability)]
        pl_net = Decimal("0")   # Dr-Cr of P&L accounts (profit is negative here)
        gst_net = Decimal("0")  # Dr-Cr of GST input + output (positive = excess input)

        for (t, acc_id), net in bal.items():
            if t != "CC" or not net:
                continue
            cc = ccs.get(acc_id)
            grp = groups.get(cc.group_id) if cc else None
            is_pl = cc is None or bool(cc.pl_linked) or (grp is not None and grp.head_under == "Profit & Loss")
            if is_pl:
                pl_net += net          # incl. CC lines without a CC account
                continue
            sg = sgs.get(cc.sub_group_id)
            parent = sgs.get(sg.parent_id) if sg and sg.parent_id else None
            names = [sg.sub_group_name if sg else None, parent.sub_group_name if parent else None]
            label = cc.cc_name
            is_asset_grp = "asset" in (grp.group_name or "").lower() if grp else net > 0
            if cc.cc_code in _CODE_SLOTS:
                A[_CODE_SLOTS[cc.cc_code]].append((cc.cc_code, label, net))
            elif is_asset_grp:
                slot = _slot(names, _ASSET_SLOTS, "B7")
                if slot == "GST":
                    gst_net += net
                else:
                    A[slot].append((cc.cc_code, label, net))
            else:
                slot = _slot(names + [grp.group_name if grp else None], _LIAB_SLOTS, "C5")
                if slot == "GST":
                    gst_net += net
                else:
                    L[slot].append((cc.cc_code, label, -net))

        # Closing stock: material expensed at GRN but still at site, valued from
        # the stock ledger — an asset, and the same amount less cost (more profit)
        from app.modules.finance.accounting.closing_stock import closing_stock_active, stock_total
        if closing_stock_active():
            stock = stock_total(to_date, project_code)
            if stock:
                # shown on Stock in Hand (STIH), added to its ledger balance (0 normally)
                idx = next((k for k, it in enumerate(A["B1"]) if it[0] == "STIH"), None)
                if idx is None:
                    stih = CCCode.query.filter_by(cc_code="STIH").first()
                    A["B1"].append(("STIH", stih.cc_name if stih else "Stock in Hand", stock))
                else:
                    code, label, val = A["B1"][idx]
                    A["B1"][idx] = (code, label, val + stock)
                pl_net -= stock

        # Vendors / customers
        v_ids = [k[1] for k in bal if k[0] == "Vendor" and k[1]]
        vendors = {v.id: v for v in Vendor.query.filter(Vendor.id.in_(v_ids)).all()} if v_ids else {}
        debtors = creditors = Decimal("0")
        vendor_dr = customer_cr = Decimal("0")
        for (t, vid), net in bal.items():
            if t != "Vendor" or not net:
                continue
            v = vendors.get(vid)
            is_customer = bool(v and v.is_debtor)
            if net > 0:
                if is_customer:
                    debtors += net
                else:
                    vendor_dr += net           # advance / excess paid to a supplier
            else:
                if is_customer:
                    customer_cr += -net        # customer paid in advance
                else:
                    creditors += -net
        if vendor_dr:
            A["B4"].append(("CAVD", "Vendor debit balances (advance / excess paid)", vendor_dr))
        if customer_cr:
            L["C5"].append(("CLCA", "Customer credit balances (advance received)", customer_cr))

        # Bank / cash
        b_ids = [k[1] for k in bal if k[0] == "BankCash" and k[1]]
        banks = {b.id: b for b in BankCash.query.filter(BankCash.id.in_(b_ids)).all()} if b_ids else {}
        bank_accounts, bank_total, cash_total = [], Decimal("0"), Decimal("0")
        # CC codes kept in the Bank Accounts / Cash-in-hand sub-groups
        for code, label, net in A.pop("BANK", []):
            if net < 0:
                L["C3"].append((code, f"{label} (overdrawn)", -net))
            else:
                bank_accounts.append({"code": code, "name": label, "balance": _r(net)})
                bank_total += net
        cash_total += _sum(A.pop("CASH", []))
        for (t, bid), net in bal.items():
            if t != "BankCash" or not net:
                continue
            b = banks.get(bid)
            name = (b.bank_name or b.bank_holder_name or b.bank_code) if b else str(bid)
            if net < 0:   # overdrawn → short-term borrowing
                L["C3"].append((b.bank_code if b else None, f"{name} (overdrawn)", -net))
            elif b and (b.type or "").upper() == "CASH":
                cash_total += net
            else:
                bank_accounts.append({"code": b.bank_code if b else None, "name": name, "balance": _r(net)})
                bank_total += net

        # ── Equity & liabilities ──────────────────────────────────────────
        capital_items = L["EQ_CAPITAL"]
        reserves = _sum(L["EQ_RESERVE"]) + (-pl_net)      # profit raises reserves
        capital_total = _sum(capital_items) + reserves

        b11, b13 = L["B1_1"], L["B1_3"]
        nctb = _sum(b11) + _sum(b13)
        ncl_total = nctb + _sum(L["B3_NCTL"]) + _sum(L["B4_NCTP"])

        gst_payable = -gst_net if gst_net < 0 else Decimal("0")
        gst_excess = gst_net if gst_net > 0 else Decimal("0")
        c_total = (_sum(L["C1"]) + _sum(L["C2"]) + creditors + _sum(L["C3"]) + _sum(L["C4"])
                   + _sum(L["C5"]) + gst_payable)
        el_total = capital_total + ncl_total + c_total

        equity_and_liabilities = {
            "A_capitalAccount": {
                "label": "Capital account",
                "A1_shareholdersFund": {"label": "Shareholder's fund", "items": _items(capital_items),
                                        "total": _r(_sum(capital_items))},
                "A2_CRSF": {"code": "CRSF", "label": "Reserves & surplus (Profit & Loss A/c)", "value": _r(reserves)},
                "total": _r(capital_total),
            },
            "B_nonCurrentLiability": {
                "label": "Non-current liability",
                "B1_NCTB": {
                    "code": "NCTB", "label": "Long-term borrowings",
                    "B1_1_securedBanking": {"label": "Secured loans", "items": _items(b11), "total": _r(_sum(b11))},
                    "B1_2_securedNonBanking": {"label": "Secured loan — non-banking", "items": [], "total": 0.0},
                    "B1_3_unsecuredBanking": {"label": "Unsecured loans", "items": _items(b13), "total": _r(_sum(b13))},
                    "B1_4_unsecuredNonBanking": {"label": "Unsecured loan — non-banking", "items": [], "total": 0.0},
                    "total": _r(nctb),
                },
                "B2_NCDT": {"code": "NCDT", "label": "Deferred tax liabilities", "value": 0.0},
                "B3_NCTL": {"code": "NCTL", "label": "Other long-term liabilities", "value": _r(_sum(L["B3_NCTL"]))},
                "B4_NCTP": {"code": "NCTP", "label": "Long-term provisions", "value": _r(_sum(L["B4_NCTP"]))},
                "total": _r(ncl_total),
            },
            "C_currentLiabilities": {
                "label": "Current liabilities",
                "C1_CLDT": {"code": "CLDT", "label": "Duties & taxes (TDS / PF / ESIC)", "value": _r(_sum(L["C1"]))},
                "C2_CLSC": {"code": "CLSC", "label": "Sundry creditors", "value": _r(creditors + _sum(L["C2"]))},
                "C3_CLTB": {"code": "CLTB", "label": "Short-term borrowings (incl. overdrawn bank)",
                            "value": _r(_sum(L["C3"]))},
                "C4_CLTP": {"code": "CLTP", "label": "Short-term provisions", "value": _r(_sum(L["C4"]))},
                "C5_CLOT": {"label": "Other current liabilities", "items": _items(L["C5"]), "total": _r(_sum(L["C5"]))},
                "C6_CLGP": {"code": "CLGP", "label": "GST payable (output − input)", "value": _r(gst_payable)},
                "total": _r(c_total),
            },
            "grandTotal": _r(el_total),
        }

        # ── Assets ────────────────────────────────────────────────────────
        a1 = A["A1"]
        nca_total = _sum(a1) + _sum(A["A2"]) + _sum(A["A5"])
        b1 = A["B1"]
        ca_total = (_sum(b1) + debtors + _sum(A["B3"]) + _sum(A["B8_CART"]) + _sum(A["B4"])
                    + _sum(A["B6"]) + _sum(A["B7"]) + gst_excess + bank_total + cash_total)
        assets_total = nca_total + ca_total

        assets = {
            "A_nonCurrentAssets": {
                "label": "Non-current assets",
                "A1_fixedAssets": {"label": "Fixed assets", "items": _items(a1), "total": _r(_sum(a1))},
                "A2_NCIV": {"code": "NCIV", "label": "Investments & long-term deposits", "value": _r(_sum(A["A2"]))},
                "A3_NCTA": {"code": "NCTA", "label": "Deferred tax assets", "value": 0.0},
                "A4_LTLA": {"code": "LTLA", "label": "Long-term loans & advances", "value": 0.0},
                "A5_NCCA": {"code": "NCCA", "label": "Other non-current assets", "value": _r(_sum(A["A5"]))},
                "total": _r(nca_total),
            },
            "B_currentAssets": {
                "label": "Current assets",
                "B1_CACS": {"code": "CACS", "label": "Closing stock / work in progress", "items": _items(b1),
                            "total": _r(_sum(b1))},
                "B3_CASD": {"code": "CASD", "label": "Sundry debtors (invoiced − received)",
                            "value": _r(debtors + _sum(A["B3"]))},
                "B8_CART": {"code": "CART", "label": "Retention / security receivable", "value": _r(_sum(A["B8_CART"]))},
                "B4_CALA": {"code": "CALA", "label": "Short-term loans & advances", "items": _items(A["B4"]),
                            "total": _r(_sum(A["B4"]))},
                "B5_CACI": {"code": "CACI", "label": "Current investments", "value": 0.0},
                "B6_CATS": {"code": "CATS", "label": "TDS receivable", "value": _r(_sum(A["B6"]))},
                "B7_CAOA": {"code": "CAOA", "label": "Other current assets", "value": _r(_sum(A["B7"]))},
                "B_gstExcessInput": {"label": "GST excess input credit", "value": _r(gst_excess)},
                "B8_CABA": {"code": "CABA", "label": "Bank accounts", "accounts": bank_accounts, "total": _r(bank_total)},
                "B9_CACH": {"code": "CACH", "label": "Cash in hand", "value": _r(cash_total)},
                "total": _r(ca_total),
            },
            "grandTotal": _r(assets_total),
        }

        return res("Balance sheet fetched", {
            "equityAndLiabilities": equity_and_liabilities,
            "assets": assets,
            "difference": _r(assets_total - el_total),
            "filters": {
                "projectCode": project_code,
                "fromDate": str(from_date) if from_date else None,
                "toDate": str(to_date) if to_date else None,
            },
        }, 200)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)

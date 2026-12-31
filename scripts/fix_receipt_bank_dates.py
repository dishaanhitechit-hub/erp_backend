#!/usr/bin/env python3
"""
fix_receipt_bank_dates.py — date sale receipts on their bank statement line.

A receipt mapped to a bank statement line now takes the line's date. Receipts saved
before that change carry the day they were keyed in. This script sets their entry date
to the bank date. A receipt itself posts nothing to accounts (its billings do, on their
own date), so no posting is touched. Automatic loan repayments keep their date.

Default is a DRY RUN. Nothing is saved unless --apply.

Usage:
  cd erp_backend
  python3 scripts/fix_receipt_bank_dates.py            # dry run
  python3 scripts/fix_receipt_bank_dates.py --apply    # save
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["SCHEDULER_MODE"] = "off"


def main(apply):
    from app.extensions import db
    from app.models.bankStatement import BankTransactionLink
    from app.models.saleReceipt import SaleReceiptMaster
    from app.modules.finance.bank_statement.service import set_receipt_date

    print("DB:", db.engine.url.render_as_string(hide_password=True), "| APPLY" if apply else "| DRY RUN")
    changed = 0
    for r in (SaleReceiptMaster.query.join(BankTransactionLink, BankTransactionLink.receipt_id == SaleReceiptMaster.id)
              .order_by(SaleReceiptMaster.id).all()):
        old = r.entry_date
        new = set_receipt_date(r)
        if new != old:
            changed += 1
            print(f"  {r.project_code} receipt {r.receipt_no}: {old} -> {new}")
    print(f"{changed} receipt(s) re-dated")
    if apply:
        db.session.commit()
        print("Saved.")
    else:
        db.session.rollback()
        print("Dry run — nothing saved. Run again with --apply to save.")


if __name__ == "__main__":
    from app import create_app
    with create_app().app_context():
        main("--apply" in sys.argv)

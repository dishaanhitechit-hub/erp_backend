#!/usr/bin/env python3
"""
fix_contra_bank_dates.py — date contra entries on their bank statement line.

A contra mapped to a bank statement line now takes the line's date (the earliest one
when it is mapped on both banks' statements). Contras saved before that change carry
the day they were keyed in. This script sets their entry date to the bank date:
  * not yet posted (Draft / Pending / Reback)  → date changed
  * posted (Approved)                           → posting reversed (never deleted) and
                                                  posted again on the bank date
Documents in a locked financial year are skipped and listed.

Default is a DRY RUN: everything runs in one transaction that is rolled back.
Nothing is saved unless --apply.

Usage:
  cd erp_backend
  SCHEDULER_MODE=off python3 scripts/fix_contra_bank_dates.py            # dry run
  SCHEDULER_MODE=off python3 scripts/fix_contra_bank_dates.py --apply    # save
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["SCHEDULER_MODE"] = "off"

APPLY = "--apply" in sys.argv


def main():
    from app import create_app
    from app.extensions import db
    from app.models.accounting import FinancialYear
    from app.models.bankStatement import BankTransactionLink
    from app.models.contraEntry import ContraEntryMaster
    from app.modules.finance.accounting.posting_engine import active_posting, post_document, reverse_posting
    from app.modules.finance.bank_statement.service import set_contra_date

    app = create_app()
    with app.app_context():
        print("DB:", db.engine.url.render_as_string(hide_password=True), "| APPLY" if APPLY else "| DRY RUN")

        def locked(d):
            fy = FinancialYear.query.filter(FinancialYear.start_date <= d, FinancialYear.end_date >= d).first()
            return bool(fy and fy.is_locked)

        ids = [r[0] for r in db.session.query(BankTransactionLink.contra_id)
               .filter(BankTransactionLink.contra_id.isnot(None)).distinct()]
        changed, reposted, skipped, errors = [], [], [], []
        for ce in ContraEntryMaster.query.filter(ContraEntryMaster.id.in_(ids)).order_by(ContraEntryMaster.id).all():
            old = ce.entry_date
            new = set_contra_date(ce)
            if new == old:
                continue
            act = active_posting("contra_entry", ce.id)
            if act is not None and (locked(act.posting_date) or locked(new)):
                ce.entry_date = old
                skipped.append((ce.voucher_no, old, new))
                continue
            sp = db.session.begin_nested()
            try:
                if act is not None:
                    reverse_posting("contra_entry", ce.id, None, remarks=f"Re-dated to bank date {new}")
                    post_document("contra_entry", ce.id, None)
                    reposted.append((ce.voucher_no, old, new))
                else:
                    changed.append((ce.voucher_no, old, new))
                sp.commit()
            except Exception as e:      # keep going; report it
                sp.rollback()
                ce.entry_date = old
                errors.append((ce.voucher_no, str(e)))

        for title, rows in (("Re-dated (not posted)", changed), ("Re-dated + re-posted", reposted),
                            ("Skipped — financial year locked", skipped)):
            print(f"\n{title}: {len(rows)}")
            for no, o, n in rows:
                print(f"  {no}: {o} -> {n}")
        if errors:
            print(f"\nErrors: {len(errors)}")
            for no, e in errors:
                print(f"  {no}: {e}")
        if APPLY:
            db.session.commit()
            print("\nSaved.")
        else:
            db.session.rollback()
            print("\nDry run — nothing saved. Run again with --apply to save.")


if __name__ == "__main__":
    main()

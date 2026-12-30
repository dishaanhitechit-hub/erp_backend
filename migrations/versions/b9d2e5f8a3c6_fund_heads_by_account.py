"""fund heads by bank / cash account: every adjustment and transfer belongs to one account

A shared head used to have one balance for all its accounts; now it has a separate
balance in each. Receipts and payments already say which account they used. Old manual
adjustments, loans and transfers did not, so they are placed here (their ledger
entries move with them):

  adjustment  the head's own account; a head shared with EVERY account has none, so
              the account its receipts / payments used most (see _likely)
  transfer    one account per pair of heads, so a loan and its repayments stay together:
              the account of the receipts that repaid it, else the heads' own account,
              else _likely of the lender

Guessed rows are printed. To correct one: delete the adjustment and enter it again in
the right account.

Revision ID: b9d2e5f8a3c6
Revises: d3f9b6c1e8a7
Create Date: 2026-12-30
"""
from collections import Counter, defaultdict

from alembic import op
import sqlalchemy as sa


revision = "b9d2e5f8a3c6"
down_revision = "d3f9b6c1e8a7"
branch_labels = None
depends_on = None


def upgrade():
    for table in ("fund_head_adjustments", "fund_head_transfers"):
        op.add_column(table, sa.Column("bank_cash_id", sa.Integer(), sa.ForeignKey("bank_cash.id"), nullable=True))
    _backfill(op.get_bind())


def _backfill(conn):
    q = lambda sql, **kw: conn.execute(sa.text(sql), kw).fetchall()

    heads = {r.id: r for r in q("SELECT id, parent_id, bank_cash_id, is_shared FROM fund_heads")}
    shares = defaultdict(set)
    for r in q("SELECT head_id, bank_cash_id FROM fund_head_shares"):
        shares[r.head_id].add(r.bank_cash_id)

    def root(hid):
        seen = set()
        while heads[hid].parent_id and hid not in seen:
            seen.add(hid)
            hid = heads[hid].parent_id
        return heads[hid]

    def allowed(hid):                                   # None = every account
        r = root(hid)
        return None if r.is_shared else shares[r.id] | {r.bank_cash_id}

    used, used_by_project = defaultdict(Counter), defaultdict(Counter)
    for r in q("SELECT head_id, project_code, bank_cash_id, COUNT(*) AS n FROM fund_head_entries "
               "WHERE source_type IN ('sale_receipt', 'bill_payment') AND bank_cash_id IS NOT NULL GROUP BY 1, 2, 3"):
        used[(r.head_id, r.project_code)][r.bank_cash_id] += r.n
        used_by_project[r.project_code][r.bank_cash_id] += r.n
    linked = defaultdict(list)
    for r in q("SELECT p.project_code, b.id FROM bank_cash_project bp JOIN projects p ON p.id = bp.project_id "
               "JOIN bank_cash b ON b.id = bp.bank_cash_id ORDER BY (b.status = 'Active') DESC, (b.type = 'BANK') DESC, b.id"):
        linked[r.project_code].append(r.id)

    def likely(hid, project):
        for counter in (used[(hid, project)], used_by_project[project]):
            if counter:
                return min(counter, key=lambda b: (-counter[b], b))
        return linked[project][0] if linked[project] else None

    def place(table, source, row_id, bank):
        conn.execute(sa.text(f"UPDATE {table} SET bank_cash_id = :b WHERE id = :i"), {"b": bank, "i": row_id})
        conn.execute(sa.text("UPDATE fund_head_entries SET bank_cash_id = :b WHERE source_type = :s AND source_id = :i"),
                     {"b": bank, "s": source, "i": row_id})

    for a in q("SELECT id, adjustment_no, head_id, project_code FROM fund_head_adjustments ORDER BY id"):
        bank = heads[a.head_id].bank_cash_id
        if bank is None:
            bank = likely(a.head_id, a.project_code)
            print(f"  fund heads: {a.adjustment_no} (project {a.project_code}) had no account, placed in bank_cash {bank}")
        if bank is not None:
            place("fund_head_adjustments", "fund_head_adjustment", a.id, bank)

    pairs, repaid_from = defaultdict(list), defaultdict(set)
    for t in q("SELECT t.id, t.transfer_no, t.transfer_type, t.from_head_id, t.project_code, t.to_head_id, t.to_project_code, "
               "CASE r.payment_mode WHEN 'Bank' THEN r.bank_ac_id WHEN 'Cash' THEN r.cash_ac_id "
               "ELSE COALESCE(r.bank_ac_id, r.cash_ac_id) END AS receipt_bank "
               "FROM fund_head_transfers t LEFT JOIN sale_receipt_master r ON r.id = t.auto_receipt_id ORDER BY t.id"):
        key = frozenset({(t.from_head_id, t.project_code), (t.to_head_id, t.to_project_code)})
        pairs[key].append(t)
        if t.receipt_bank:
            repaid_from[key].add(t.receipt_bank)
    for key, rows in pairs.items():
        sides = sorted(key)
        limits = [x for x in (allowed(h) for h, _ in sides) if x is not None]
        common = set.intersection(*limits) if limits else None
        fits = lambda b: b is not None and (common is None or b in common)
        homes = [heads[h].bank_cash_id for h, _ in sides]
        first = rows[0]
        lender = (first.to_head_id, first.to_project_code) if first.transfer_type == "REPAYMENT" \
            else (first.from_head_id, first.project_code)
        candidates = (list(repaid_from[key]) if len(repaid_from[key]) == 1 else []) + homes
        bank = next((b for b in candidates if fits(b)), None)
        if bank is None:
            guess = likely(*lender)
            bank = guess if fits(guess) else (min(common) if common else guess)
            print(f"  fund heads: {', '.join(t.transfer_no for t in rows)} had no account, placed in bank_cash {bank}")
        if bank is not None:
            for t in rows:
                place("fund_head_transfers", "fund_head_transfer", t.id, bank)


def downgrade():
    # entries keep their account: the old code only used it for display
    for table in ("fund_head_transfers", "fund_head_adjustments"):
        op.drop_column(table, "bank_cash_id")

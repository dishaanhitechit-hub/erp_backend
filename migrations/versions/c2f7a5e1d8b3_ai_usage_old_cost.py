"""ai usage: cost of the requests made before the cost was recorded

Prices of deepseekv4.1-flash-1214 on 2 Jan 2027, in rupees per 1 million tokens: input 14, output 55. The cached part of
these requests was not recorded, so all input counts at the full price (a little too much rather than too little).

Revision ID: c2f7a5e1d8b3
Revises: a9d4e7c2b6f1
Create Date: 2027-01-03 00:20:00.000000

"""
from alembic import op

revision = 'c2f7a5e1d8b3'
down_revision = 'a9d4e7c2b6f1'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        UPDATE ai_usage SET cost_inr = ROUND((input_tokens * 14 + output_tokens * 55) / 1000000.0, 6)
        WHERE cost_inr IS NULL AND pages IS NULL AND status = 'ok' AND model = 'deepseekv4.1-flash-1214'
    """)


def downgrade():
    pass    # the cost is right either way

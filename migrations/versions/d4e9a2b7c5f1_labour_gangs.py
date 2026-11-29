"""labour gang master; mobilizations point at a gang

Revision ID: d4e9a2b7c5f1
Revises: c3d8f1a6b2e4
Create Date: 2026-11-29 10:00:00

Creates labour_gangs, adds gang_mobilizations.gang_id and backfills one gang per
distinct (gang code / leader) already on the register. The old per-row columns
(gang_code, leader_id, trade, contractor, origin_state) are kept as history.
"""
from alembic import op
import sqlalchemy as sa


revision = 'd4e9a2b7c5f1'
down_revision = 'c3d8f1a6b2e4'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('labour_gangs',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('code', sa.String(length=40), nullable=True),
    sa.Column('leader_name', sa.String(length=200), nullable=False),
    sa.Column('leader_phone', sa.String(length=20), nullable=True),
    sa.Column('trade', sa.String(length=100), nullable=True),
    sa.Column('contractor', sa.String(length=200), nullable=True),
    sa.Column('origin_state', sa.String(length=100), nullable=True),
    sa.Column('strength', sa.Integer(), nullable=True),
    sa.Column('status', sa.String(length=20), nullable=False, server_default='Active'),
    sa.Column('remarks', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=True),
    sa.Column('updated_at', sa.DateTime(), nullable=True),
    sa.Column('created_by', sa.Integer(), nullable=True),
    sa.ForeignKeyConstraint(['created_by'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('code', name='uq_labour_gangs_code')
    )
    op.create_index('ix_labour_gangs_leader_name', 'labour_gangs', ['leader_name'])

    op.add_column('gang_mobilizations', sa.Column('gang_id', sa.Integer(), nullable=True))
    op.create_foreign_key('fk_gang_mobilizations_gang_id', 'gang_mobilizations', 'labour_gangs',
                          ['gang_id'], ['id'], ondelete='RESTRICT')
    op.create_index('ix_gang_mobilizations_gang_id', 'gang_mobilizations', ['gang_id'])

    # Backfill: one gang per code (or per "G-<id>" when the row had no code), leader from the old contact link,
    # strength from its planned manpower.
    op.execute("""
        WITH src AS (
            SELECT DISTINCT ON (COALESCE(NULLIF(m.gang_code, ''), 'G-' || LPAD(m.id::text, 3, '0')))
                   COALESCE(NULLIF(m.gang_code, ''), 'G-' || LPAD(m.id::text, 3, '0')) AS code,
                   COALESCE(gm.name, 'Unknown leader') AS leader_name, gm.mobile AS phone,
                   m.trade, m.contractor, m.origin_state, m.planned, m.created_by
            FROM gang_mobilizations m
            LEFT JOIN gang_members gm ON gm.id = m.leader_id
            ORDER BY COALESCE(NULLIF(m.gang_code, ''), 'G-' || LPAD(m.id::text, 3, '0')), m.id
        )
        INSERT INTO labour_gangs (code, leader_name, leader_phone, trade, contractor, origin_state, strength,
                                  status, created_at, updated_at, created_by)
        SELECT code, leader_name, phone, trade, contractor, origin_state, NULLIF(planned, 0), 'Active', NOW(), NOW(), created_by
        FROM src
    """)
    op.execute("""
        UPDATE gang_mobilizations m SET gang_id = g.id
        FROM labour_gangs g
        WHERE g.code = COALESCE(NULLIF(m.gang_code, ''), 'G-' || LPAD(m.id::text, 3, '0'))
    """)


def downgrade():
    op.drop_index('ix_gang_mobilizations_gang_id', table_name='gang_mobilizations')
    op.drop_constraint('fk_gang_mobilizations_gang_id', 'gang_mobilizations', type_='foreignkey')
    op.drop_column('gang_mobilizations', 'gang_id')
    op.drop_index('ix_labour_gangs_leader_name', table_name='labour_gangs')
    op.drop_table('labour_gangs')

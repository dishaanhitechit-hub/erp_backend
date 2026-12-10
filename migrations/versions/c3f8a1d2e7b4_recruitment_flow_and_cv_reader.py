"""recruitment flow: stage reasons, stage history, CV profile fields

Revision ID: c3f8a1d2e7b4
Revises: e94ca96c0e3c
Create Date: 2026-12-10 16:30:00

"""
from alembic import op
import sqlalchemy as sa


revision = "c3f8a1d2e7b4"
down_revision = "e94ca96c0e3c"
branch_labels = None
depends_on = None


NEW_CANDIDATE_COLUMNS = [
    ("stage_before_exit", sa.String(length=30)),
    ("status_reason", sa.String(length=150)),
    ("status_remarks", sa.Text()),
    ("follow_up_date", sa.Date()),
    ("stage_changed_at", sa.DateTime()),
    ("current_location", sa.String(length=120)),
    ("current_company", sa.String(length=150)),
    ("current_designation", sa.String(length=150)),
    ("total_experience", sa.String(length=30)),
    ("skills", sa.Text()),
    ("education", sa.Text()),
    ("cv_summary", sa.Text()),
    ("cv_parsed", sa.Text()),
    ("match_score", sa.Integer()),
    ("match_notes", sa.Text()),
    ("created_by", sa.String(length=100)),
]


def upgrade():
    with op.batch_alter_table("candidates", schema=None) as batch_op:
        for name, type_ in NEW_CANDIDATE_COLUMNS:
            batch_op.add_column(sa.Column(name, type_, nullable=True))

    op.create_table(
        "candidate_stage_history",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("candidate_id", sa.Integer(), nullable=False),
        sa.Column("from_stage", sa.String(length=30), nullable=True),
        sa.Column("to_stage", sa.String(length=30), nullable=False),
        sa.Column("reason", sa.String(length=150), nullable=True),
        sa.Column("remarks", sa.Text(), nullable=True),
        sa.Column("changed_by", sa.String(length=100), nullable=True),
        sa.Column("changed_at", sa.DateTime(), server_default=sa.text("now()"), nullable=True),
        sa.ForeignKeyConstraint(["candidate_id"], ["candidates.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_candidate_stage_history_candidate_id", "candidate_stage_history", ["candidate_id"], unique=False
    )

    # Existing candidates: start their timeline at their current stage.
    op.execute(
        """
        INSERT INTO candidate_stage_history (candidate_id, from_stage, to_stage, remarks, changed_at)
        SELECT id, NULL, COALESCE(stage, 'Applied'), 'Stage before history tracking started',
               COALESCE(created_at, now())
        FROM candidates
        """
    )
    op.execute("UPDATE candidates SET stage_changed_at = created_at WHERE stage_changed_at IS NULL")


def downgrade():
    op.drop_index("ix_candidate_stage_history_candidate_id", table_name="candidate_stage_history")
    op.drop_table("candidate_stage_history")
    with op.batch_alter_table("candidates", schema=None) as batch_op:
        for name, _ in reversed(NEW_CANDIDATE_COLUMNS):
            batch_op.drop_column(name)

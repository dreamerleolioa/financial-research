"""Persist resumable validation comparison reports and their individually replaceable pages."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = 'f07b8c9d0e1f'
down_revision = 'ef6a7b8c9d0e'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('radar_gap_reports',
        sa.Column('id', sa.String(64), primary_key=True),
        sa.Column('run_date', sa.Date(), nullable=False),
        sa.Column('baseline', JSONB(), nullable=False),
        sa.Column('last_change', JSONB()),
        sa.Column('calendar_revision', sa.String(64)),
        sa.Column('applicable', sa.Boolean(), nullable=False),
        sa.Column('state', sa.String(16), nullable=False),
        sa.Column('step', sa.Integer(), nullable=False),
        sa.Column('result', JSONB()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False))
    op.create_index('idx_radar_gap_report_pending', 'radar_gap_reports', ['state', 'updated_at'])
    op.create_table('radar_gap_report_pages',
        sa.Column('report_id', sa.String(64), sa.ForeignKey('radar_gap_reports.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('signal_date', sa.Date(), primary_key=True),
        sa.Column('page_number', sa.Integer(), primary_key=True),
        sa.Column('candidate_ids', JSONB(), nullable=False),
        sa.Column('revision', JSONB(), nullable=False),
        sa.Column('summary', JSONB()))


def downgrade():
    op.drop_table('radar_gap_report_pages')
    op.drop_table('radar_gap_reports')

from ai_stock_sentinel.operations.online_ddl import apply
revision = 'a1b2c3d4e5f7'
down_revision = 'f07b8c9d0e1f'
operation = ('create_table', 'daily_radar_validation_read_snapshots', (('snapshot_key', 'text'), ('market', 'text'), ('as_of_date', 'text'), ('lookback_days', 'integer'), ('schema_version', 'text'), ('source_watermark', 'text'), ('payload', 'jsonb'), ('updated_at', 'timestamptz')))
def upgrade():
    apply(operation)
def downgrade():
    raise NotImplementedError

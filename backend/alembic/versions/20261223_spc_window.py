"""Index SPC sample windows and prevent duplicate rule alarms without dropping history."""
import sqlalchemy as sa

from alembic import op

revision = "20261223_spc_window"
down_revision = "20261223_attachment_budget"
branch_labels = None
depends_on = None


def upgrade():
    # Missing series on older alarms means the main chart. A previous incident
    # may have an acknowledgement or a CAPA, so never merge duplicates here.
    op.execute("""
        DO $$
        BEGIN
          IF EXISTS (
            SELECT 1 FROM spc_alarms WHERE batch_id IS NOT NULL
            GROUP BY ic_id, batch_id, rule_no, coalesce(series, 'main') HAVING count(*) > 1
          ) THEN
            RAISE EXCEPTION 'Review duplicate SPC alarms before applying the SPC window migration';
          END IF;
        END $$;
    """)
    op.create_index("uq_spc_alarm_batch_rule_series", "spc_alarms",
                    ["ic_id", "batch_id", "rule_no", sa.text("coalesce(series, 'main')")],
                    unique=True, postgresql_where=sa.text("batch_id IS NOT NULL"))
    op.create_index("ix_spc_closed_alarms", "spc_alarms", ["ic_id", "rule_no", "series", "batch_id"],
                    postgresql_where=sa.text("status = 'closed'"))
    op.create_index("ix_spc_open_window", "sample_batches", ["ic_id", "sampled_at", "batch_id"],
                    postgresql_where=sa.text("is_locked IS FALSE"))
    op.create_index("ix_spc_inspected_batches", "sample_batches", ["ic_id", "created_at", "batch_id"],
                    postgresql_where=sa.text("inspected_count > 0"))
    op.create_index("ix_spc_values_sequence", "sample_values", ["batch_id", "sequence_no"])


def downgrade():
    op.drop_index("ix_spc_values_sequence", table_name="sample_values")
    op.drop_index("ix_spc_inspected_batches", table_name="sample_batches")
    op.drop_index("ix_spc_open_window", table_name="sample_batches")
    op.drop_index("ix_spc_closed_alarms", table_name="spc_alarms")
    op.drop_index("uq_spc_alarm_batch_rule_series", table_name="spc_alarms")

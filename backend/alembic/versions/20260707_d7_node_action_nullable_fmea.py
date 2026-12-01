"""D7 node action: allow rule-engine fallback rows (no linked FMEA).

Revision ID: 20260707_d7_null_fmea
Revises: 20260706_lessons
Create Date: 2026-07-07

Background: US-E2E-01 acceptance found that D7 prevention node actions do not appear without an FMEA hit. After adding rule-engine fallback recommendations,
these fallback recommendations have no linked FMEA (fmea_id is empty), so capa_d7_node_action.fmea_id must be nullable to record
confirm/skip actions. failure_mode_node_id stays NOT NULL; fallback recommendations use a synthetic key (rule:<hash>).
The unique index becomes COALESCE(fmea_id, zero UUID) so fallback rows are deduplicated too.
"""
from alembic import op
import sqlalchemy as sa

revision: str = "20260707_d7_null_fmea"
down_revision: str | None = "20260706_lessons"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE capa_d7_node_action ALTER COLUMN fmea_id DROP NOT NULL")
    # Rebuild unique index: empty fmea_id folds to the zero UUID so fallback rows are deduplicated too
    op.execute("DROP INDEX IF EXISTS ix_capa_d7_node_unique")
    op.execute(
        "CREATE UNIQUE INDEX ix_capa_d7_node_unique ON capa_d7_node_action "
        "(capa_id, COALESCE(fmea_id, '00000000-0000-0000-0000-000000000000'::uuid), "
        "failure_mode_node_id, COALESCE(failure_cause_node_id, ''))"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_capa_d7_node_unique")
    op.execute(
        "CREATE UNIQUE INDEX ix_capa_d7_node_unique ON capa_d7_node_action "
        "(capa_id, fmea_id, failure_mode_node_id, COALESCE(failure_cause_node_id, ''))"
    )
    # Before rolling back to NOT NULL, rows with empty fmea_id (fallback actions) must be removed, otherwise ALTER fails
    op.execute("DELETE FROM capa_d7_node_action WHERE fmea_id IS NULL")
    op.execute("ALTER TABLE capa_d7_node_action ALTER COLUMN fmea_id SET NOT NULL")
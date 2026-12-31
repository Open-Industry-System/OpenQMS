"""Keep an append-only record of employee decisions on FMEA applicability."""
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision = "20261231_impact_mappings"
down_revision = "20261231_r7_d3_merge"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "fmea_impact_mappings",
        sa.Column("mapping_id", UUID(), primary_key=True),
        sa.Column("report_id", UUID(), sa.ForeignKey("capa_eightd.report_id"), nullable=False),
        sa.Column("fmea_id", UUID(), sa.ForeignKey("fmea_documents.fmea_id"), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("actor_id", UUID(), sa.ForeignKey("users.user_id"), nullable=False),
        sa.Column("version_id", UUID(), sa.ForeignKey("fmea_versions.version_id"), nullable=False),
        sa.Column("basis_hash", sa.String(64), nullable=False),
        sa.Column("confirmed", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("report_id", "fmea_id", "sequence", name="uq_impact_mapping_sequence"),
        sa.CheckConstraint("sequence > 0", name="ck_impact_mapping_sequence"),
    )
    op.execute("""
        CREATE TRIGGER r7_mapping_guard BEFORE UPDATE OR DELETE ON fmea_impact_mappings
        FOR EACH ROW EXECUTE FUNCTION r7_impact_ledger_guard()
    """)


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT FROM fmea_impact_mappings)")):
        raise RuntimeError("Cannot discard FMEA mappings")
    op.drop_table("fmea_impact_mappings")

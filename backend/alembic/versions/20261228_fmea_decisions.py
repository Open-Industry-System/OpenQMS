"""Track independent engineering decisions and bind new design approvals."""
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision = "20261228_fmea_decisions"
down_revision = "20261227_r7_security_merge"
branch_labels = None
depends_on = None


def _approval(types):
    connection = op.get_bind()
    schema = connection.dialect.identifier_preparer.quote_schema(connection.scalar(sa.text("SELECT current_schema()")))
    op.execute(f"""
CREATE OR REPLACE FUNCTION {schema}.r7_impact_approval_generation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF NEW.r7_approved_scope_generation IS DISTINCT FROM OLD.r7_approved_scope_generation
           OR (OLD.r7_approved_scope_generation IS NOT NULL
               AND (NEW.version_id, NEW.fmea_id, NEW.factory_id, NEW.major_no, NEW.minor_no,
                    NEW.change_type, NEW.snapshot, NEW.sha256_hash)
                   IS DISTINCT FROM (OLD.version_id, OLD.fmea_id, OLD.factory_id, OLD.major_no, OLD.minor_no,
                    OLD.change_type, OLD.snapshot, OLD.sha256_hash)) THEN
            RAISE EXCEPTION 'R7 approval scope is immutable' USING ERRCODE='23514';
        END IF;
        RETURN NEW;
    END IF;
    NEW.r7_approved_scope_generation := NULL;
    IF NEW.change_type = 'approve' AND NEW.major_no > 0 AND NEW.minor_no = 0 THEN
        SELECT r7_scope_generation INTO NEW.r7_approved_scope_generation
          FROM {schema}.fmea_documents
         WHERE fmea_id=NEW.fmea_id AND factory_id=NEW.factory_id AND fmea_type IN ({types})
           FOR SHARE;
    END IF;
    RETURN NEW;
END $$
""")


def upgrade():
    _approval("'PFMEA','DFMEA'")
    op.create_table(
        "fmea_impact_decisions",
        sa.Column("decision_id", UUID(), primary_key=True),
        sa.Column("result_id", UUID(), sa.ForeignKey("agent_results.result_id"), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("actor_id", UUID(), sa.ForeignKey("users.user_id"), nullable=False),
        sa.Column("choice", sa.String(12), nullable=False),
        sa.Column("reason", sa.String(500), nullable=False),
        sa.Column("reviewed_version_id", UUID(), sa.ForeignKey("fmea_versions.version_id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("result_id", "sequence", name="uq_impact_decision_sequence"),
        sa.CheckConstraint("sequence > 0 AND choice IN ('update','skip','verify','resolved') "
                           "AND (choice = 'update' OR length(btrim(reason)) > 0)", name="ck_impact_decision"),
    )
    op.execute("""
        CREATE TRIGGER r7_decision_guard BEFORE UPDATE OR DELETE ON fmea_impact_decisions
        FOR EACH ROW EXECUTE FUNCTION r7_impact_ledger_guard()
    """)


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT FROM fmea_impact_decisions)")):
        raise RuntimeError("Cannot discard engineering decisions")
    op.drop_table("fmea_impact_decisions")
    _approval("'PFMEA'")

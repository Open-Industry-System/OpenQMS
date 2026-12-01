"""Add capa_ppt_export + agent_review_skill tables (US-E2E-01.10)

Revision ID: 20260708_capa_ppt_review_sk
Revises: 20260708_d7_node_action_status
Create Date: 2026-07-08
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID, JSONB


revision = "20260708_capa_ppt_review_sk"
# ↓↓↓ must be replaced with the real head recorded by Step 0 `alembic heads` (e.g. "20260708_d7_node_action_status").
# ↓↓↓ keeping the angle-bracket placeholder <...> = invalid migration; alembic upgrade reports Can't locate revision.
down_revision = "20260708_d7_node_action_status"
branch_labels = None
depends_on = None


DEFAULT_REVIEW_SKILL_CONTENT = """## 8D \u62a5\u544a PPT \u5ba1\u67e5\u6807\u51c6

\u5ba1\u67e5 PPT \u5185\u5bb9\u662f\u5426\u7b26\u5408 8D \u62a5\u544a\u8981\u6c42\uff1a
1. \u5c01\u9762\u9f50\u5168\uff088D \u5355\u53f7\u3001\u6807\u9898\u3001\u4e25\u91cd\u5ea6\u3001\u4ea7\u54c1\u7ebf\u3001\u53d1\u8d77\u4eba\u3001\u72b6\u6001\u3001\u65e5\u671f\uff09
2. D1-D8 \u5404\u9875\u975e\u7a7a\uff0c\u5185\u5bb9\u6765\u81ea\u843d\u5e93\u6570\u636e
3. D4 \u6839\u56e0\u5206\u6790\u542b\u9a8c\u8bc1\u8bb0\u5f55\uff08method/result/is_verified + \u8bc1\u636e\u9644\u4ef6\u5f15\u7528\uff09
4. D7 \u9884\u9632\u590d\u53d1\u542b node-action \u5904\u7f6e\u8bb0\u5f55
5. \u8054\u52a8\u9644\u5f55\u542b\u5173\u8054 FMEA \u8282\u70b9\u8be6\u60c5 + SCAR/\u4f9b\u5e94\u5546\u98ce\u9669\u9884\u8b66\u5355\u53f7\u4e0e\u72b6\u6001
6. \u751f\u6210\u4fe1\u606f\u9875\u542b\u7248\u672c\u4e0e\u5ba1\u67e5\u72b6\u6001
\u8fd4\u56de JSON: {passed: bool, issues: [str], suggestions: [str]}
"""


def upgrade() -> None:
    op.create_table(
        "capa_ppt_export",
        sa.Column("export_id", UUID(as_uuid=True), primary_key=True),
        sa.Column("capa_id", UUID(as_uuid=True), sa.ForeignKey("capa_eightd.report_id", ondelete="CASCADE"), nullable=False),
        sa.Column("factory_id", UUID(as_uuid=True), sa.ForeignKey("factories.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("tenant_schema", sa.String(63)),
        sa.Column("generated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("generated_by", UUID(as_uuid=True), sa.ForeignKey("users.user_id"), nullable=False),
        sa.Column("version", sa.String(40), nullable=False),
        sa.Column("file_url", sa.String(500)),
        sa.Column("review_status", sa.String(20), server_default="skipped", nullable=False),
        sa.Column("review_rounds", sa.Integer, server_default="0", nullable=False),
        sa.Column("review_report", JSONB),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_capa_ppt_export_capa_id", "capa_ppt_export", ["capa_id"])

    op.create_table(
        "agent_review_skill",
        sa.Column("skill_id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_schema", sa.String(63)),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("content", sa.Text, nullable=False),
        sa.Column("version", sa.Integer, server_default="1", nullable=False),
        sa.Column("is_active", sa.Boolean, server_default="true", nullable=False),
        sa.Column("updated_by", UUID(as_uuid=True), sa.ForeignKey("users.user_id")),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    # COALESCE unique index: prevents several skills with the same name and tenant_schema=NULL (PG NULL != NULL)
    op.create_index(
        "uq_review_skill_tenant_name",
        "agent_review_skill",
        [sa.text("COALESCE(tenant_schema, '')"), "name"],
        unique=True,
    )
    # seed default skill (tenant_schema='public' is the global default tenants fall back to)
    op.execute(
        sa.text("""
            INSERT INTO agent_review_skill (skill_id, tenant_schema, name, content, version, is_active)
            VALUES (gen_random_uuid(), 'public', 'capa_ppt_review', :content, 1, true)
            ON CONFLICT DO NOTHING
        """).bindparams(sa.bindparam("content", DEFAULT_REVIEW_SKILL_CONTENT))
    )


def downgrade() -> None:
    op.drop_index("uq_review_skill_tenant_name", table_name="agent_review_skill")
    op.drop_index("ix_capa_ppt_export_capa_id", table_name="capa_ppt_export")
    op.drop_table("agent_review_skill")
    op.drop_table("capa_ppt_export")

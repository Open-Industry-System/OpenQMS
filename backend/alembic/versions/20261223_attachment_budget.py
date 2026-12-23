"""Reserve deployment-wide capacity for private files, including legacy data."""
import sqlalchemy as sa

from alembic import context, op

revision = "20261223_attachment_budget"
down_revision = "20261223_erp_supplier_scope"
branch_labels = None
depends_on = None


def upgrade():
    if context.get_x_argument(as_dictionary=True).get("schema"):
        return
    op.create_table(
        "agent_attachment_retained",
        sa.Column("storage_namespace", sa.String(160), primary_key=True),
        sa.Column("attachment_id", sa.Uuid(), primary_key=True),
        sa.Column("reserved_bytes", sa.BigInteger(), nullable=False),
        sa.Column("pending", sa.Boolean(), nullable=False),
        sa.CheckConstraint("reserved_bytes >= 0", name="ck_attachment_retained_size"),
        schema="public",
    )
    # Offline upgrade with upload workers drained. Only count existing physical
    # tables owned by registered namespaces. No filenames, users or payloads.
    op.execute("""
        DO $$
        DECLARE ns text;
        BEGIN
          FOR ns IN
            SELECT n.nspname FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relname = 'agent_task_attachments' AND c.relkind = 'r'
              AND (n.nspname = 'public' OR n.nspname IN (SELECT schema_name FROM public.tenants))
          LOOP
            EXECUTE format($sql$
                INSERT INTO public.agent_attachment_retained
                SELECT storage_namespace, attachment_id,
                       CASE WHEN status = 'scanning' THEN 20971520 ELSE coalesce(byte_size, 20971520) END,
                       status = 'scanning'
                FROM %I.agent_task_attachments
                WHERE status IN ('scanning', 'promoting', 'available', 'purging')
            $sql$, ns);
          END LOOP;
        END $$;
    """)


def downgrade():
    if not context.get_x_argument(as_dictionary=True).get("schema"):
        op.drop_table("agent_attachment_retained", schema="public")

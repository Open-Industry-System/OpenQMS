"""Backfill only live charges from registered attachment tables."""
import sqlalchemy as sa

from alembic import command
from tests.migrations.test_agent_mainline_merge_db import _config


def test_upgrade_counts_registered_and_public_files(mig_db_url):
    cfg = _config(mig_db_url)
    engine = sa.create_engine(mig_db_url.replace("postgresql+asyncpg://", "postgresql+psycopg://"))
    try:
        command.stamp(cfg, "20261223_erp_supplier_scope")
        with engine.begin() as db:
            db.execute(sa.text("CREATE TABLE public.tenants (schema_name text)"))
            db.execute(sa.text("INSERT INTO public.tenants VALUES ('tenant_registered'), ('tenant_missing')"))
            for schema in ("public", "tenant_registered", "tenant_unregistered"):
                if schema != "public":
                    db.execute(sa.text(f"CREATE SCHEMA {schema}"))
                db.execute(sa.text(f"""
                    CREATE TABLE {schema}.agent_task_attachments (
                        storage_namespace text, attachment_id uuid, byte_size bigint, status text
                    )
                """))
                db.execute(sa.text(f"""
                    INSERT INTO {schema}.agent_task_attachments
                    SELECT :ns, gen_random_uuid(), 7, status
                    FROM unnest(ARRAY['scanning','promoting','available','purging','failed_storage','purged'])
                        AS s(status)
                """), {"ns": schema})
        command.upgrade(cfg, "20261223_attachment_budget")
        with engine.connect() as db:
            assert db.execute(sa.text("""
                SELECT storage_namespace, count(*), sum(reserved_bytes), count(*) FILTER (WHERE pending)
                FROM public.agent_attachment_retained GROUP BY storage_namespace ORDER BY storage_namespace
            """)).all() == [(ns, 4, 20 * 1024 * 1024 + 21, 1) for ns in ("public", "tenant_registered")]
        command.downgrade(cfg, "20261223_erp_supplier_scope")
        assert not sa.inspect(engine).has_table("agent_attachment_retained", schema="public")
    finally:
        engine.dispose()

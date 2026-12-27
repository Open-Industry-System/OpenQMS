"""Separate tenant AQL defaults from factory-owned product-line overrides."""

from alembic import op
import sqlalchemy as sa

revision = "20261223_iqc_aql_scope"
down_revision = "20261205_r6_main_merge"
branch_labels = None
depends_on = None

TABLE = "iqc_aql_configs"


def upgrade() -> None:
    # Migration 035 gave the pre-existing tenant defaults a placeholder factory.
    op.alter_column(TABLE, "factory_id", nullable=True)
    op.execute("UPDATE iqc_aql_configs SET factory_id = NULL WHERE product_line_code IS NULL")
    op.create_check_constraint("ck_iqc_aql_config_scope", TABLE,
        "(factory_id IS NULL) = (product_line_code IS NULL)")
    op.drop_index("uq_config_key_product_line", table_name=TABLE)
    op.create_index("uq_config_key_product_line", TABLE, ["config_key", "factory_id", "product_line_code"],
        unique=True, postgresql_where=sa.text("product_line_code IS NOT NULL"))


def downgrade() -> None:
    # Restore the legacy placeholder. Do not collapse conflicting line overrides.
    op.drop_index("uq_config_key_product_line", table_name=TABLE)
    op.create_index("uq_config_key_product_line", TABLE, ["config_key", "product_line_code"],
        unique=True, postgresql_where=sa.text("product_line_code IS NOT NULL"))
    op.drop_constraint("ck_iqc_aql_config_scope", TABLE, type_="check")
    op.execute("""
        UPDATE iqc_aql_configs SET factory_id = (
            SELECT id FROM factories ORDER BY (code = 'DEFAULT') DESC, created_at, id LIMIT 1
        ) WHERE product_line_code IS NULL
    """)
    op.alter_column(TABLE, "factory_id", nullable=False)

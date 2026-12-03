"""Store PPAP customer package identity and its approved evidence files."""

import sqlalchemy as sa
from alembic import op


revision = "20261202_ppap_customer_export"
down_revision = "20261116_security_main_merge"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("supplier_ppap_submissions") as batch:
        batch.add_column(sa.Column("submission_direction", sa.String(10), nullable=True))
        batch.add_column(sa.Column("drawing_revision", sa.String(80), nullable=True))
        batch.add_column(sa.Column("trial_batch_no", sa.String(100), nullable=True))
        batch.add_column(sa.Column("customer_requirement_version", sa.String(100), nullable=True))

    with op.batch_alter_table("supplier_ppap_elements") as batch:
        batch.add_column(sa.Column("disposition", sa.String(12), nullable=True))
        batch.add_column(sa.Column("source_version", sa.String(200), nullable=True))
        batch.add_column(sa.Column("evidence_filename", sa.String(200), nullable=True))
        batch.add_column(sa.Column("evidence_content", sa.LargeBinary(), nullable=True))
        batch.add_column(sa.Column("evidence_revision", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("supplier_ppap_elements") as batch:
        batch.drop_column("evidence_revision")
        batch.drop_column("evidence_content")
        batch.drop_column("evidence_filename")
        batch.drop_column("source_version")
        batch.drop_column("disposition")

    with op.batch_alter_table("supplier_ppap_submissions") as batch:
        batch.drop_column("customer_requirement_version")
        batch.drop_column("trial_batch_no")
        batch.drop_column("drawing_revision")
        batch.drop_column("submission_direction")

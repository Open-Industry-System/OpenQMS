"""Keep PPAP material and binary attachments attached to their reviewed version."""

import sqlalchemy as sa
from alembic import op

revision = "20261202_ppap_archive"
down_revision = "20261202_ppap_review_evidence"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("supplier_ppap_elements", sa.Column("document_revision", sa.Integer(), server_default="1", nullable=False))
    op.execute("""
        UPDATE supplier_ppap_elements AS element
        SET document_revision = submission.revision
        FROM supplier_ppap_submissions AS submission
        WHERE element.submission_id = submission.submission_id AND submission.revision <> 1
    """)


def downgrade():
    connection = op.get_bind()
    if connection.execute(sa.text("""
        SELECT EXISTS(
            SELECT 1 FROM supplier_ppap_elements AS element
            JOIN supplier_ppap_submissions AS submission ON element.submission_id = submission.submission_id
            WHERE element.document_revision <> submission.revision
        )
    """)).scalar():
        raise RuntimeError("PPAP 历史版本已有归档，降级会丢失版本归属")
    op.drop_column("supplier_ppap_elements", "document_revision")

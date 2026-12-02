"""Allow recording a checklist disposition of not applicable."""

import sqlalchemy as sa
from alembic import op

revision = "20261202_ppap_disposition"
down_revision = "20261202_ppap_archive"
branch_labels = None
depends_on = None


def upgrade():
    op.alter_column("supplier_ppap_elements", "disposition", existing_type=sa.String(12), type_=sa.String(20))


def downgrade():
    if op.get_bind().execute(sa.text(
        "SELECT EXISTS (SELECT 1 FROM supplier_ppap_elements WHERE length(disposition) > 12)"
    )).scalar():
        raise RuntimeError("PPAP 清单含不适用项目，降级会丢失处理方式")
    op.alter_column("supplier_ppap_elements", "disposition", existing_type=sa.String(20), type_=sa.String(12))

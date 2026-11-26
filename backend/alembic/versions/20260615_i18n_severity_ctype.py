"""i18n: convert capa severity and audit customer_type from Chinese to codes

Revision ID: 20260615_i18n_severity_ctype
Revises: 20260615_i18n_sc_category_codes
Create Date: 2026-06-15

Note: customer_complaints.severity is intentionally left as Chinese literals —
the backend VALID_SEVERITIES validator and dashboard counting logic depend on
those values, and the frontend reverse-maps them for display. Only capa_eightd
severity (no backend validator; frontend already expects codes) is converted.
"""
from typing import Sequence, Union

from alembic import op


revision: str = "20260615_i18n_severity_ctype"
down_revision: Union[str, None] = "20260615_i18n_sc_category_codes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # CAPA 8D severity: Chinese labels -> language-independent codes.
    op.execute("UPDATE capa_eightd SET severity = 'fatal' WHERE severity = '\u81f4\u547d'")
    op.execute("UPDATE capa_eightd SET severity = 'serious' WHERE severity = '\u4e25\u91cd'")
    op.execute("UPDATE capa_eightd SET severity = 'general' WHERE severity = '\u4e00\u822c'")
    op.execute("UPDATE capa_eightd SET severity = 'minor' WHERE severity = '\u8f7b\u5fae'")
    # Customer audit customer_type: only the "other" option was stored in Chinese.
    op.execute("UPDATE audit_plans SET customer_type = 'other' WHERE customer_type = '\u5176\u4ed6'")


def downgrade() -> None:
    op.execute("UPDATE audit_plans SET customer_type = '\u5176\u4ed6' WHERE customer_type = 'other'")
    op.execute("UPDATE capa_eightd SET severity = '\u8f7b\u5fae' WHERE severity = 'minor'")
    op.execute("UPDATE capa_eightd SET severity = '\u4e00\u822c' WHERE severity = 'general'")
    op.execute("UPDATE capa_eightd SET severity = '\u4e25\u91cd' WHERE severity = 'serious'")
    op.execute("UPDATE capa_eightd SET severity = '\u81f4\u547d' WHERE severity = 'fatal'")

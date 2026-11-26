"""Neutral English codes for stored enum values; German default texts.

Revision ID: 20261125_neutral_codes
Revises: 20261116_security_main_merge
Create Date: 2026-11-25

Rewrites legacy Chinese stored values to language-independent codes:
customer complaint / CAPA severity (fatal/serious/general/minor), audit
customer type (other), audit checklist results (conform/nonconform/
not_applicable), MSA attribute decisions (pass/fail), gauge department
(laboratory), quality goal period (monthly/quarterly/yearly), CAPA D5
categories (preventive/detection/corrective) and legacy FMEA wizard
placeholders. Replaces the two CHECK constraints that listed Chinese values.
Default texts inserted by older migrations (role names, default factory,
AQL config descriptions, review skill, demo PLM data) become German.
Immutable version snapshots and audit logs are not touched.

The statements live in app.core.legacy_value_codes and are shared with the
tenant delta tv015_neutral_codes.
"""
from alembic import op

from app.core.legacy_value_codes import downgrade_statements, run, upgrade_statements

revision = "20261125_neutral_codes"
down_revision = "20261116_security_main_merge"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run(op.execute, upgrade_statements())


def downgrade() -> None:
    run(op.execute, downgrade_statements())

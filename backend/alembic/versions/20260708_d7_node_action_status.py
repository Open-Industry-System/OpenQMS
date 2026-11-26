"""Add capa_d7_node_action.status column (US-E2E-01.3)

Revision ID: 20260708_d7_node_action_status
Revises: 20260707_d7_null_fmea
Create Date: 2026-07-08
"""
from alembic import op
import sqlalchemy as sa


revision = "20260708_d7_node_action_status"
down_revision = "20260707_d7_null_fmea"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # PostgreSQL adds a NOT NULL DEFAULT column in one statement and backfills all existing rows with the default
    op.add_column(
        "capa_d7_node_action",
        sa.Column(
            "status",
            sa.String(length=20),
            nullable=False,
            server_default="pending",
        ),
    )


def downgrade() -> None:
    op.drop_column("capa_d7_node_action", "status")

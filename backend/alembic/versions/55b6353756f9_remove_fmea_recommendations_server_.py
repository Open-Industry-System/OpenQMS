"""Remove fmea_recommendations server_default, set empty arrays to NULL

Revision ID: 55b6353756f9
Revises: 6a0278942e30
Create Date: 2026-06-02 15:35:53.800298
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = '55b6353756f9'
down_revision: Union[str, None] = '6a0278942e30'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Set never-computed empty arrays [] to NULL (historic data cannot distinguish "not computed" from "computed as empty")
    op.execute("UPDATE spc_alarms SET fmea_recommendations = NULL WHERE fmea_recommendations = '[]'::jsonb")

    # 2. Drop server_default
    op.alter_column(
        'spc_alarms',
        'fmea_recommendations',
        server_default=None,
        existing_type=postgresql.JSONB(astext_type=sa.Text()),
        existing_nullable=True,
    )


def downgrade() -> None:
    # Restore server_default
    op.alter_column(
        'spc_alarms',
        'fmea_recommendations',
        server_default='[]',
        existing_type=postgresql.JSONB(astext_type=sa.Text()),
        existing_nullable=True,
    )

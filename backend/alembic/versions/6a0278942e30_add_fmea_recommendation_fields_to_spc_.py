"""Add FMEA recommendation fields to spc_alarms

Revision ID: 6a0278942e30
Revises: 20260602_change_impact
Create Date: 2026-06-02 15:09:08.600570
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = '6a0278942e30'
down_revision: Union[str, None] = '20260602_change_impact'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'spc_alarms',
        sa.Column(
            'fmea_recommendations',
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
            server_default='[]',
            comment='\u7f13\u5b58\u7684FMEA\u63a8\u8350\u5217\u8868'
        )
    )
    op.add_column(
        'spc_alarms',
        sa.Column(
            'confirmed_fmea_id',
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey('fmea_documents.fmea_id'),
            nullable=True,
            comment='\u7528\u6237\u786e\u8ba4\u7684FMEA\u6587\u6863ID'
        )
    )
    op.add_column(
        'spc_alarms',
        sa.Column(
            'confirmed_fmea_node_id',
            sa.String(50),
            nullable=True,
            comment='\u7528\u6237\u786e\u8ba4\u7684FMEA\u8282\u70b9ID\uff08\u5982 fm_1\uff09\uff0c\u4e0e confirmed_fmea_id \u6210\u5bf9\u4f7f\u7528'
        )
    )


def downgrade() -> None:
    op.drop_column('spc_alarms', 'confirmed_fmea_node_id')
    op.drop_column('spc_alarms', 'confirmed_fmea_id')
    op.drop_column('spc_alarms', 'fmea_recommendations')

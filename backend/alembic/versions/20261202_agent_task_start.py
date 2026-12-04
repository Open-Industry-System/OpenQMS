"""Seed the independent Agent initiation permission in the public business schema."""

from alembic import op


revision = "20261202_agent_task_start"
down_revision = "20261202_iqc_workflow"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        INSERT INTO role_permissions (id, role_id, module, permission_level)
        SELECT gen_random_uuid(), id, 'agent_task', CASE WHEN role_key = 'field_qe' THEN 2 ELSE 0 END
        FROM role_definitions
        WHERE role_key IN ('admin', 'manager', 'viewer', 'customer_qe', 'supplier_qe', 'field_qe', 'planning_qe')
        ON CONFLICT (role_id, module) DO NOTHING
    """)


def downgrade() -> None:
    op.execute("DELETE FROM role_permissions WHERE module = 'agent_task'")

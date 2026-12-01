import uuid

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from pathlib import Path
from sqlalchemy import create_engine


WIDEN_REV = "20260710_widen_audit_action"
WIDEN_PARENT = "20260709_conclusion_retrycount"


def _cfg(mig_url: str) -> Config:
    root = Path(__file__).resolve().parents[2]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", mig_url)
    cfg.set_main_option("script_location", str(root / "alembic"))
    return cfg


def test_widen_audit_action_downgrade_blocked_with_long_action(mig_db_url):
    """When audit rows with action >20 chars exist after the upgrade, the downgrade must refuse explicitly."""
    command.upgrade(_cfg(mig_db_url), WIDEN_REV)

    engine = create_engine(mig_db_url.replace("postgresql+asyncpg://", "postgresql+psycopg://"))
    with engine.connect() as conn:
        conn.execute(sa.text(
            "INSERT INTO audit_logs (log_id, table_name, record_id, action, operated_at) "
            "VALUES (gen_random_uuid(), 'capa_eightd', gen_random_uuid(), 'D4_VERIFICATION_PASSED', now())"
        ))
        conn.commit()
    engine.dispose()

    with pytest.raises(RuntimeError, match="action >20 chars"):
        command.downgrade(_cfg(mig_db_url), WIDEN_PARENT)


def test_widen_audit_action_downgrade_succeeds_without_long_action(mig_db_url):
    """Without long action rows the downgrade narrows the column normally."""
    command.upgrade(_cfg(mig_db_url), WIDEN_REV)

    engine = create_engine(mig_db_url.replace("postgresql+asyncpg://", "postgresql+psycopg://"))
    with engine.connect() as conn:
        conn.execute(sa.text(
            "INSERT INTO audit_logs (log_id, table_name, record_id, action, operated_at) "
            "VALUES (gen_random_uuid(), 'capa_eightd', gen_random_uuid(), 'CREATE', now())"
        ))
        conn.commit()
    engine.dispose()

    command.downgrade(_cfg(mig_db_url), WIDEN_PARENT)

    engine = create_engine(mig_db_url.replace("postgresql+asyncpg://", "postgresql+psycopg://"))
    with engine.connect() as conn:
        col = conn.execute(sa.text(
            "SELECT character_maximum_length FROM information_schema.columns "
            "WHERE table_name='audit_logs' AND column_name='action'"
        )).one()
        assert col[0] == 20
    engine.dispose()

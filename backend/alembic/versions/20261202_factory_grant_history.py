"""Distinguish deliberately managed factory grants from legacy default factories."""

from alembic import op
import sqlalchemy as sa

revision = "20261202_factory_grant_history"
down_revision = "20261202_supplier_risk_evidence"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("users", sa.Column("factory_grants_registered", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.execute("""
        UPDATE users AS account SET factory_grants_registered = true
        WHERE EXISTS (SELECT 1 FROM user_factories WHERE user_id = account.user_id)
    """)
    op.execute("""
        CREATE FUNCTION remember_factory_grant() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            UPDATE users SET factory_grants_registered = true
            WHERE user_id = NEW.user_id AND NOT factory_grants_registered;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER remember_factory_grant_insert
        AFTER INSERT ON user_factories FOR EACH ROW EXECUTE FUNCTION remember_factory_grant()
    """)


def downgrade():
    if op.get_bind().execute(sa.text("""
        SELECT EXISTS(
            SELECT 1 FROM users AS account
            WHERE factory_grants_registered AND factory_id IS NOT NULL
              AND NOT EXISTS(SELECT 1 FROM user_factories WHERE user_id = account.user_id)
        )
    """)).scalar():
        raise RuntimeError("已撤销工厂授权的账号仍有默认选择，降级会错误恢复权限")
    op.execute("DROP TRIGGER remember_factory_grant_insert ON user_factories")
    op.execute("DROP FUNCTION remember_factory_grant()")
    op.drop_column("users", "factory_grants_registered")

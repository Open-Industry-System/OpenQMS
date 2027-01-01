"""Merge the published security and PFMEA impact tenant migration histories."""

revision = "tv029_r7_security_merge"
down_revision = ("tv028_mes_scope", "tv026_r7_pfmea_impact")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass

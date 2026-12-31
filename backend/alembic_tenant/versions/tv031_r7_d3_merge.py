"""Join the FMEA decisions and D3 history revisions without replaying either."""

revision = "tv031_r7_d3_merge"
down_revision = ("tv030_fmea_decisions", "tv029_d3_history")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass

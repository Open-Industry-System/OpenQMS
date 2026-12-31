"""Join the FMEA decisions and D3 history revisions without replaying either."""

revision = "20261231_r7_d3_merge"
down_revision = ("20261228_fmea_decisions", "20261230_d3_history")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass

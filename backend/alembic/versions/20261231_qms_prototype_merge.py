"""Join reviewed investigation drafts and FMEA mappings without replaying either."""

revision = "20261231_qms_prototype_merge"
down_revision = ("20261231_impact_mappings", "20261231_investigation_draft")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass

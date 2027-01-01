"""Join reviewed investigation drafts and FMEA mappings without replaying either."""

revision = "tv033_qms_prototype_merge"
down_revision = ("tv032_impact_mappings", "tv030_investigation_draft")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass

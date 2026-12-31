"""Module-owned employee workflow for PFMEA title and control revision drafts."""

from app.core.permissions import Module, PermissionLevel
from app.services.agent.permissions.types import ApprovalFloor, CapabilitySpec

PFMEA_REVISION_DRAFT = CapabilitySpec(
    "fmea.save_revision_draft", Module.FMEA, "command", PermissionLevel.EDIT,
    ApprovalFloor.HUMAN, "none", approver_level=PermissionLevel.EDIT, self_approval_allowed=True,
    target_required=True,
)

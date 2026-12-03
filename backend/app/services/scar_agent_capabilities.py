"""Employee confirmation can save a SCAR draft in the supplier-quality module."""

from app.core.permissions import Module, PermissionLevel
from app.services.agent.permissions.types import ApprovalFloor, CapabilitySpec

SCAR_DRAFT = CapabilitySpec(
    "scar.save_draft", Module.SCAR, "command", PermissionLevel.EDIT,
    ApprovalFloor.HUMAN, "none", approver_level=PermissionLevel.EDIT, self_approval_allowed=True,
    target_required=True,
)

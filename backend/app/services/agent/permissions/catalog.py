"""Lookup for module-owned Agent capabilities and controlled read profiles."""
from dataclasses import replace
from types import MappingProxyType

from app.core.permissions import Module, PermissionLevel
from app.services.capa_agent_capabilities import CAPA_CAPABILITIES
from app.services.fmea_agent_capabilities import PFMEA_REVISION_DRAFT
from app.services.scar_agent_capabilities import SCAR_DRAFT
from .types import ApprovalFloor, CapabilitySpec
from app.services.agent_runtime.message_delivery_policy import TEXT_PROFILE


EVIDENCE_MODULES = MappingProxyType({
    "iqc.read_inspection": Module.IQC,
    "supplier.read_quality": Module.SUPPLIER,
    "fmea.read_failure_chain": Module.FMEA,
    "cp.read_characteristics": Module.PLANNING,
    "erp.read_receipt": Module.ERP,
    "mes.read_production": Module.MES,
    "plm.read_revision": Module.PLM,
})
_EVIDENCE_CAPABILITIES = MappingProxyType({
    name: CapabilitySpec(name, module, "context", PermissionLevel.VIEW, ApprovalFloor.DENY, "masked")
    for name, module in EVIDENCE_MODULES.items()
})

_LOCAL_METADATA_CAPABILITIES = MappingProxyType({
    "capa.d4.candidate.propose.v1": CAPA_CAPABILITIES["capa.d4.candidate.propose.v1"],
    PFMEA_REVISION_DRAFT.id: PFMEA_REVISION_DRAFT,
    SCAR_DRAFT.id: SCAR_DRAFT,
    **{name: replace(spec, approval_floor=ApprovalFloor.DIRECT) for name, spec in _EVIDENCE_CAPABILITIES.items()},
    "capa.d4.summary.masked.v1": replace(CAPA_CAPABILITIES["capa.d4.summary.masked.v1"],
        approval_floor=ApprovalFloor.DIRECT),
})


_LOCAL_TEXT_CAPABILITIES = MappingProxyType({
    "capa.d4.root_cause_candidate.masked.v1": replace(
        CAPA_CAPABILITIES["capa.d4.root_cause_candidate.masked.v1"], approval_floor=ApprovalFloor.DIRECT),
})


def get_capability(id: str, *, profile: str = "baseline") -> CapabilitySpec | None:
    if profile == "baseline":
        if id == PFMEA_REVISION_DRAFT.id:
            return PFMEA_REVISION_DRAFT
        if id == SCAR_DRAFT.id:
            return SCAR_DRAFT
        return CAPA_CAPABILITIES.get(id) or _EVIDENCE_CAPABILITIES.get(id)
    if profile == "local_metadata_v1":
        return _LOCAL_METADATA_CAPABILITIES.get(id)
    if profile == 'model_d5_proposal_v1':
        if id in {'capa.d4.root_cause_candidate.masked.v1', 'capa.d5.proposal.save.v1', 'capa.d5.proposal.replace.v1'}:
            return replace(CAPA_CAPABILITIES[id], approval_floor=ApprovalFloor.DIRECT)
        return None
    if profile == 'model_d5_proposal_r6_v1':
        if id in {'capa.d2.snapshot.v1', 'capa.d3.snapshot.v1',
                  'capa.d4.root_cause_candidate.masked.v1',
                  'capa.d5.proposal.save.v1', 'capa.d5.proposal.replace.v1'}:
            return replace(CAPA_CAPABILITIES[id], approval_floor=ApprovalFloor.DIRECT)
        return None
    if profile == 'model_d4_candidate_v1':
        if id in {'capa.d2.snapshot.v1', 'capa.d3.snapshot.v1',
                  'capa.d4.candidate.propose.v1', 'capa.d4.fmea_input.masked.v1'}:
            return replace(CAPA_CAPABILITIES[id], approval_floor=ApprovalFloor.DIRECT)
        return None
    if profile == TEXT_PROFILE:
        return _LOCAL_TEXT_CAPABILITIES.get(id)
    return None

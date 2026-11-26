from enum import Enum


class EightDState(str, Enum):
    D1_TEAM = "D1_TEAM"
    D2_DESCRIPTION = "D2_DESCRIPTION"
    D3_INTERIM = "D3_INTERIM"
    D4_ROOT_CAUSE = "D4_ROOT_CAUSE"
    D5_CORRECTION = "D5_CORRECTION"
    D6_VERIFICATION = "D6_VERIFICATION"
    D7_PREVENTION = "D7_PREVENTION"
    D7_COMPLETED = "D7_COMPLETED"
    D8_GATE_PENDING = "D8_GATE_PENDING"
    D8_APPROVAL_PENDING = "D8_APPROVAL_PENDING"
    D8_CLOSURE = "D8_CLOSURE"
    ARCHIVED = "ARCHIVED"


EIGHTD_TRANSITIONS: dict[EightDState, list[EightDState]] = {
    EightDState.D1_TEAM: [EightDState.D2_DESCRIPTION],
    EightDState.D2_DESCRIPTION: [EightDState.D3_INTERIM, EightDState.D1_TEAM],
    EightDState.D3_INTERIM: [EightDState.D4_ROOT_CAUSE],
    EightDState.D4_ROOT_CAUSE: [EightDState.D5_CORRECTION, EightDState.D3_INTERIM],
    EightDState.D5_CORRECTION: [EightDState.D6_VERIFICATION],
    EightDState.D6_VERIFICATION: [EightDState.D7_PREVENTION, EightDState.D5_CORRECTION],
    EightDState.D7_PREVENTION: [EightDState.D7_COMPLETED],
    EightDState.D7_COMPLETED: [EightDState.D8_GATE_PENDING],
    EightDState.D8_GATE_PENDING: [EightDState.D8_APPROVAL_PENDING],
    EightDState.D8_APPROVAL_PENDING: [EightDState.D8_CLOSURE, EightDState.D7_PREVENTION],
    EightDState.D8_CLOSURE: [EightDState.ARCHIVED],
    EightDState.ARCHIVED: [],
}


def can_transition(current: EightDState, target: EightDState) -> bool:
    return target in EIGHTD_TRANSITIONS.get(current, [])


# linear advance table: only D1->D6->D7_PREVENTION and D8_CLOSURE->ARCHIVED.
# shell/branch states (D7_PREVENTION/D7_COMPLETED/D8_GATE_PENDING/D8_APPROVAL_PENDING) are not in the table,
# forcing advance_capa to pass target_state explicitly (_linear_next raises).
_LINEAR_NEXT: dict[EightDState, EightDState] = {
    EightDState.D1_TEAM: EightDState.D2_DESCRIPTION,
    EightDState.D2_DESCRIPTION: EightDState.D3_INTERIM,
    EightDState.D3_INTERIM: EightDState.D4_ROOT_CAUSE,
    EightDState.D4_ROOT_CAUSE: EightDState.D5_CORRECTION,
    EightDState.D5_CORRECTION: EightDState.D6_VERIFICATION,
    EightDState.D6_VERIFICATION: EightDState.D7_PREVENTION,
    EightDState.D8_CLOSURE: EightDState.ARCHIVED,
}


def _linear_next(current: EightDState) -> EightDState:
    """For the service layer: next state of a linear advance. Shell/branch states raise (explicit target_state required)."""
    if current not in _LINEAR_NEXT:
        raise ValueError(f"Status {current.value} requires an explicit target_state; no linear advance")
    return _LINEAR_NEXT[current]


def _linear_next_safe(status: str) -> EightDState | None:
    """For the permission layer: resolve the actual target when target_state=None.
    States without a linear edge return None (EDIT default branch); D8_CLOSURE returns ARCHIVED (hits the archive APPROVE edge).
    Shares the _LINEAR_NEXT table with _linear_next but never raises."""
    try:
        current = EightDState(status)
    except ValueError:
        return None
    return _LINEAR_NEXT.get(current)


_CLOSED_STATES = {EightDState.D8_CLOSURE, EightDState.ARCHIVED}


def is_capa_open_value(status: str | EightDState) -> bool:
    """Python value check: D8_CLOSURE/ARCHIVED -> False, everything else (incl. the 3 new states) -> True."""
    return EightDState(status) not in _CLOSED_STATES


def capa_open_clause(column):
    """SQLAlchemy query expression: column NOT IN ('D8_CLOSURE','ARCHIVED').
    Usage: query.where(capa_open_clause(CAPAEightD.status))"""
    return column.notin_([EightDState.D8_CLOSURE.value, EightDState.ARCHIVED.value])


EIGHTD_STEP_LABELS = {
    EightDState.D1_TEAM: "D1 Team",
    EightDState.D2_DESCRIPTION: "D2 Problem description",
    EightDState.D3_INTERIM: "D3 Interim containment",
    EightDState.D4_ROOT_CAUSE: "D4 Root cause analysis",
    EightDState.D5_CORRECTION: "D5 Permanent corrective actions",
    EightDState.D6_VERIFICATION: "D6 Implementation verification",
    EightDState.D7_PREVENTION: "D7 Prevent recurrence",
    EightDState.D7_COMPLETED: "D7 Completed",
    EightDState.D8_GATE_PENDING: "D8 Document gate",
    EightDState.D8_APPROVAL_PENDING: "D8 Pending approval",
    EightDState.D8_CLOSURE: "D8 Closure",
    EightDState.ARCHIVED: "Archived",
}

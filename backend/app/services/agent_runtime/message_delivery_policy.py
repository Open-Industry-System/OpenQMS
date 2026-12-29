"""Server-owned restrictions on message content before runtime delivery."""
import json

from sqlalchemy import select

from app.models.agent_task import AgentTaskMessage
from app.services.agent_runtime.model_egress import D4_PROFILE, R6_PROFILE

TEXT_PROFILE = 'local_d4_root_cause_text_v1'
START_MESSAGE = 'deliver_d4_root_cause_candidate_v1'
D4_START_MESSAGE = 'analyze_d4_candidate_v1'

_REVISION_PROFILES = {D4_START_MESSAGE: D4_PROFILE, START_MESSAGE: R6_PROFILE}
_D4_ALTERNATIVE = (
    'Look for a different causal mechanism, not a rewording. Compare plausible 6M branches using only '
    'current evidence and identify a check that distinguishes them. No previous candidate is supplied. '
    'If evidence cannot support an alternative, do not invent or save one. State what evidence is missing.'
)
_REVISION_INSTRUCTIONS = {
    'concise': 'Use concise wording and keep the essential details.',
    'detail': 'Explain relevant reasoning and practical details more fully.',
    'bullets': 'Organize the answer as short bullet points.',
    'simple': 'Use plain language and explain necessary technical terms.',
    'verify': 'Describe how the employee can verify the hypothesis or check the effectiveness of the measure.',
    'prevention': 'Emphasize how the proposed approach could prevent recurrence.',
    'actionable': 'State the concrete next actions and how to carry them out.',
    'alternative': 'Consider a different plausible hypothesis or corrective approach supported by the authorized evidence.',
    'evidence': 'Explain which authorized evidence supports the result and where evidence is missing.',
    'risk': 'Highlight material risks and uncertainties based on the authorized evidence.',
}


def is_revision_message(content):
    marker, separator, _ = content.partition(':')
    return bool(separator) and marker.strip().lower() in _REVISION_PROFILES


def revision_instructions(content, profile, *, sequence=1):
    """Resolve a bounded request to instructions owned by the server."""
    if not is_revision_message(content):
        return ()
    marker, _, spec = content.partition(':')
    operation, _, codes = spec.partition(':')
    selected = codes.split(',')
    if (sequence != 1 or profile is None or _REVISION_PROFILES.get(marker) != profile
            or operation != 'revise' or not 1 <= len(selected) <= 4
            or len(set(selected)) != len(selected)
            or any(code not in _REVISION_INSTRUCTIONS for code in selected)
            or {'concise', 'detail'} <= set(selected)):
        raise ValueError('Revision intent unavailable')
    return tuple(
        _D4_ALTERNATIVE if profile == D4_PROFILE and code == 'alternative' else _REVISION_INSTRUCTIONS[code]
        for code in selected
    )


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Duplicate intent key')
    return result


def validate_revision_continuation(content, initial_text):
    """Validate and normalize a confirmation without additional source context."""
    if len(content) > 128 or not content.isascii():
        raise PermissionError('Message unavailable')
    intent = 'continue_d4' if initial_text.startswith(D4_START_MESSAGE) else 'continue_d5'
    try:
        payload = json.loads(content, object_pairs_hook=_unique_object)
    except (TypeError, ValueError):
        raise PermissionError('Message unavailable') from None
    expected = {'intent': intent, 'additional_context': 'none'}
    if payload != expected:
        raise PermissionError('Message unavailable')
    return json.dumps(expected, separators=(',', ':'))


async def initial_revision_message(db, task_id):
    content = await db.scalar(select(AgentTaskMessage.content).where(
        AgentTaskMessage.task_id == task_id, AgentTaskMessage.sequence == 1))
    return content if content is not None and is_revision_message(content) else None


def require_profile_message_contents(profile, rows):
    for row in rows:
        if profile == TEXT_PROFILE and row.content != START_MESSAGE:
            raise PermissionError('Message unavailable')
        if is_revision_message(row.content):
            try:
                revision_instructions(row.content, profile, sequence=row.sequence)
            except ValueError:
                raise PermissionError('Message unavailable') from None

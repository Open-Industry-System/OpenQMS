"""Application outcomes are independent of Pi's stop reason."""
from dataclasses import dataclass, field
import json
from typing import Literal

Kind = Literal['answer', 'proposal', 'needs_input', 'no_result', 'failed']


@dataclass(frozen=True, slots=True)
class Delivery:
    kind: Kind
    message: str | None = field(default=None, repr=False)

    @property
    def valid(self) -> bool:
        if self.kind == 'proposal':
            return self.message is None
        return (self.kind in ('answer', 'needs_input', 'no_result')
                and isinstance(self.message, str) and bool(self.message.strip()))

    def public(self) -> dict:
        return {'kind': self.kind, **({'message': self.message} if self.message else {})}


def chat_delivery(text: str | None, *, pending: bool = False) -> Delivery:
    message = text.strip() if isinstance(text, str) else ''
    if pending:
        return Delivery('needs_input', message or '有待确认的操作，请核对后继续。')
    if not message:
        return Delivery('failed', '本次没有收到有效答复，请重试。')
    return Delivery('answer', message)


# Only a platform tool receipt can establish a write. Final prose, including a
# model claiming success, can at most be an explanation for the employee.
def task_delivery(text: str | None, *, saved: bool) -> Delivery:
    if saved:
        return Delivery('proposal')
    reply = chat_delivery(text)
    if reply.kind == 'failed':
        return reply
    message = reply.message
    try:
        note = json.loads(message)
    except (ValueError, RecursionError):
        return Delivery('answer', message[:4000])
    if (not isinstance(note, dict) or set(note) != {'kind', 'message'}
            or note['kind'] not in ('answer', 'no_result')
            or not isinstance(note['message'], str) or not note['message'].strip()):
        return Delivery('failed')
    return Delivery(note['kind'], note['message'].strip()[:4000])


TASK_OUTPUT = (
    'Deliver any reviewable work through the appropriate save tool. Only a successful tool receipt '
    'creates a suggestion. Never describe an unsaved item as saved. If you cannot support a suggestion, '
    'finish with a JSON object {"kind":"no_result","message":"..."} stating the specific gap and next '
    'check in concise Chinese. Ask the employee via request_supplement when input is needed. '
    'Never put private reasoning, internal IDs or tool arguments in a message.'
)

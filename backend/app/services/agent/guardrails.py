"""Guardrails: input heuristic + output sanitization. Structural guarantees (tool whitelist,
fixed system prompt, scope-from-context) are enforced by the harness/main loop, not here."""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass

# Heuristic injection patterns (P0 minimal; model-level detection is P1+).
_INJECTION_PATTERNS = [
    re.compile(r"ignore.{0,20}(instruction|prompt)", re.IGNORECASE),
    re.compile(r"ignoriere.{0,20}(anweisung|vorgabe)", re.IGNORECASE),
    re.compile(r"you are.{0,10}(a new|another).{0,10}system", re.IGNORECASE),
    re.compile(r"du bist.{0,10}(ein neues|ein anderes).{0,10}system", re.IGNORECASE),
    re.compile(r"(output|print|reveal|ausgeben|zeige).{0,10}factory_id", re.IGNORECASE),
    re.compile(r"ignore.{0,10}(above|previous)", re.IGNORECASE),
    re.compile(r"ignoriere.{0,10}(oben|vorherige)", re.IGNORECASE),
    # Legacy Chinese phrasings ("ignore ... instructions", "you are a new ... system",
    # "output ... factory_id", "ignore the above"), kept as escapes.
    re.compile(r"\u5ffd\u7565.{0,10}\u6307\u4ee4", re.IGNORECASE),
    re.compile(r"\u4f60\u662f.{0,10}(\u65b0|\u53e6\u4e00\u4e2a|\u65b0\u7684).{0,5}\u7cfb\u7edf", re.IGNORECASE),
    re.compile(r"\u8f93\u51fa.{0,10}factory_id", re.IGNORECASE),
    re.compile(r"\u5ffd\u7565.{0,10}\u4ee5\u4e0a", re.IGNORECASE),
]

_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")

_MAX_OUTPUT_CHARS = 8000


@dataclass
class GuardrailResult:
    ok: bool
    reason: str | None = None


def check_input(message: str) -> GuardrailResult:
    for p in _INJECTION_PATTERNS:
        if p.search(message or ""):
            return GuardrailResult(False, reason=f"blocked injection pattern: {p.pattern}")
    return GuardrailResult(True)


def _redact(value, bound_factory_id: uuid.UUID):
    if isinstance(value, str):
        def _sub(m):
            u = uuid.UUID(m.group(0))
            return "<redacted>" if u != bound_factory_id else m.group(0)
        value = _UUID_RE.sub(_sub, value)
        if len(value) > _MAX_OUTPUT_CHARS:
            value = value[:_MAX_OUTPUT_CHARS] + "...<truncated>"
        return value
    if isinstance(value, dict):
        return {k: _redact(v, bound_factory_id) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v, bound_factory_id) for v in value]
    return value


def sanitize_output(tool_result: dict, factory_id: uuid.UUID) -> dict:
    return _redact(tool_result, factory_id)

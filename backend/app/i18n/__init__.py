"""Response language support (German / English).

Service code raises and returns English message strings. Messages are
translated on the way out, based on the request's ``Accept-Language`` header
(see ``middleware.py``): ``de`` gets the German catalog text, ``en`` (and any
other language) keeps the English source.

``messages.json`` maps English source text to German. ``{}`` marks a value
that was interpolated into the message (f-string / ``str.format``);
``{0}``/``{1}`` in a German text reorder those values.
"""

from __future__ import annotations

import json
import re
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path

SUPPORTED = ("de", "en")
# UI language of the current request ("de"/"en"), set by the middleware.
request_language: ContextVar[str | None] = ContextVar("request_language", default=None)

_OUTPUT_DIRECTIVE = {
    "de": (
        "\n\n[Output language] The user's interface language is German. Respond entirely in "
        "German (Deutsch): every human-readable text value must be German. Keep the required "
        "JSON structure, keys and enum values unchanged.\n"
    ),
    "en": (
        "\n\n[Output language] The user's interface language is English. Respond entirely in "
        "English: every human-readable text value must be English. Keep the required JSON "
        "structure, keys and enum values unchanged.\n"
    ),
}
_LETTER = re.compile(r"[^\W\d_]")
# Patterns with very short fixed text would match arbitrary user data.
_MIN_PATTERN_LITERAL = 4
# Backend messages are short; pattern matching long user text costs quadratic time.
_MAX_PATTERN_TEXT = 1000


def _compile(template: str) -> re.Pattern[str]:
    literal = template.replace("{{", "\0").replace("}}", "\1")
    parts = [re.escape(p).replace("\0", "\\{").replace("\1", "\\}") for p in literal.split("{}")]
    return re.compile("^" + "(.+?)".join(parts) + "$", re.S)


Pattern = tuple[re.Pattern[str], str]


@lru_cache(maxsize=1)
def _catalog() -> tuple[dict[str, str], dict[str, list[Pattern]], list[Pattern]]:
    """Return (exact, patterns indexed by their first character, patterns starting with a value)."""
    rows: dict[str, str] = json.loads((Path(__file__).with_name("messages.json")).read_text(encoding="utf-8"))
    exact: dict[str, str] = {}
    patterns: list[tuple[int, str, Pattern]] = []
    for source, de in rows.items():
        if "{}" not in source.replace("{{", "").replace("}}", ""):
            exact.setdefault(source.replace("{{", "{").replace("}}", "}"), de)
            continue
        fixed = source.replace("{}", "")
        if len(_LETTER.findall(fixed)) < _MIN_PATTERN_LITERAL:
            continue
        patterns.append((len(fixed), source, (_compile(source), de)))
    patterns.sort(key=lambda p: -p[0])
    indexed: dict[str, list[Pattern]] = {}
    leading: list[Pattern] = []
    for _, source, pattern in patterns:
        if source.startswith("{}"):
            leading.append(pattern)
        else:
            indexed.setdefault(source[0], []).append(pattern)
    return exact, indexed, leading


def pick_language(accept_language: str | None) -> str | None:
    """Return 'de' or 'en' for the first supported language tag, else None."""
    if not accept_language:
        return None
    for part in accept_language.split(","):
        tag = part.split(";")[0].strip().lower()
        primary = tag.split("-")[0]
        if primary in SUPPORTED:
            return primary
    return None


def translate(text: str, lang: str | None) -> str:
    """Translate one known backend message to German; unknown text is returned unchanged."""
    if lang != "de" or not text or not _LETTER.search(text):
        return text
    exact, indexed, leading = _catalog()
    hit = exact.get(text)
    if hit is not None:
        return hit
    if len(text) > _MAX_PATTERN_TEXT:
        return text
    for rx, de in (*indexed.get(text[0], ()), *leading):
        m = rx.match(text)
        if m:
            values = [translate(v, lang) for v in m.groups()]
            return de.format(*values)
    return text


def translate_json(value: object, lang: str | None) -> object:
    """Recursively translate all string values of a decoded JSON document."""
    if isinstance(value, str):
        return translate(value, lang)
    if isinstance(value, list):
        return [translate_json(v, lang) for v in value]
    if isinstance(value, dict):
        return {k: translate_json(v, lang) for k, v in value.items()}
    return value


def output_language_directive(lang: str) -> str:
    """The output-language instruction for 'de' or 'en' (empty for anything else)."""
    return _OUTPUT_DIRECTIVE.get(lang, "")


def with_output_language(prompt: str) -> str:
    """Append an output-language instruction for LLM prompts (no-op outside requests)."""
    lang = request_language.get()
    if lang not in _OUTPUT_DIRECTIVE or "Output language" in prompt:
        return prompt
    return prompt + _OUTPUT_DIRECTIVE[lang]

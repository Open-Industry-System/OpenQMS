import dataclasses

import pytest


def redact(raw, terms=()):
    from app.services.capa_d4_redaction import redact_text, validate_terms
    return redact_text(raw, validate_terms(list(terms)))


@pytest.mark.parametrize('raw,terms,want,kind', [
    ('Contact sam@example.test, torque 10 N·m', (), 'Contact [email redacted], torque 10 N·m', 'email'),
    ('Number +86 138-0013-8000, temp 85°C', (), 'Number [mobile number redacted], temp 85°C', 'mobile'),
    ('ID 11010519491231002X', (), 'ID [ID number redacted]', 'id_number'),
    ('Visit https://example.test/private?id=secret', (), 'Visit [URL redacted]', 'url'),
    ('Bearer abc123_PRIVATE-token', (), '[credential redacted]', 'credential'),
    ('password=SUPER-SECRET, torque 10', (), '[credential redacted], torque 10', 'credential'),
    ('api_key: sk-private-value', (), '[credential redacted]', 'credential'),
    ('token="quoted private value" size 5', (), '[credential redacted] size 5', 'credential'),
    ('Tel: 010-12345678, speed 2000', (), 'Tel: [phone number redacted], speed 2000', 'phone'),
    ('Customer A+B and part DC-100', ('A+B',), 'Customer [literal redacted] and part DC-100', 'literal'),
    ('Customer [A].* and part', ('[A].*',), 'Customer [literal redacted] and part', 'literal'),
    ('Customer ACME', ('acme',), 'Customer [literal redacted]', 'literal'),
    ('Customer \uff21\uff23\uff2d\uff25, \u03bcm \uff15', ('acme',), 'Customer [literal redacted], \u03bcm \uff15', 'literal'),
    ('Customer Straße', ('STRASSE',), 'Customer [literal redacted]', 'literal'),
    ('Customer Café', ('Café',), 'Customer [literal redacted]', 'literal'),
    ('13800138000 and 13800138000', (), '[mobile number redacted] and [mobile number redacted]', 'mobile'),
])
def test_fixed_format_and_literal_redaction_preserves_unmatched_technical_text(raw, terms, want, kind):
    output = redact(raw, terms)
    assert output.text == want
    assert dict(output.match_counts)[kind] == (2 if raw.startswith('13800138000 and') else 1)
    assert set(dict(output.match_counts)) <= {'literal', 'credential', 'url', 'email', 'id_number', 'mobile', 'phone'}


def test_overlap_union_does_not_leave_secret_suffix_or_rescan_placeholders():
    output = redact('token=PRIVATE-SUFFIX done', ('PRIVATE',))
    assert output.text == '[literal redacted] done'
    assert dict(output.match_counts) == {'literal': 1}
    assert redact('ABCDEFG then ABC', ('ABC', 'ABCDEFG')).text == '[literal redacted] then [literal redacted]'


@pytest.mark.parametrize('raw', [None, '', 'torque 10N·m; voltage 12V; serial 00001234567890123456'])
def test_empty_and_unmatched_text_does_not_create_facts(raw):
    result = redact(raw)
    assert result.text == raw and not result.match_counts
    with pytest.raises(dataclasses.FrozenInstanceError): result.text = 'changed'


@pytest.mark.parametrize('values', [[True], [12], [''], ['   '], ['a\nb'], ['a\x00b'],
    ['ACME', 'acme'], ['\uff21\uff23\uff2d\uff25', 'acme'], ['x'*101], [f'term{i}' for i in range(51)],
    ['\u4e2d'*100+str(i) for i in range(40)]])
def test_invalid_terms_are_rejected_without_echoing_contents(values):
    from app.services.capa_d4_redaction import validate_terms
    with pytest.raises(ValueError) as error: validate_terms(values)
    assert str(error.value) == 'PREVIEW_INPUT_INVALID'


def test_body_budget_is_in_utf8_bytes_and_never_returns_partial_text():
    from app.services.capa_d4_redaction import redact_text
    with pytest.raises(ValueError) as error: redact_text('\u4e2d' * 22000, ())
    assert str(error.value) == 'PREVIEW_SOURCE_LIMIT'
    assert redact('  ACME  ', (' ACME ',)).text == '  [literal redacted]  '

"""Offline contracts at the D4 model boundary, without a provider or database."""
import pytest

from app.services.agent_runtime import message_delivery_policy as policy


def test_alternative_stays_profile_and_sequence_bound():
    revision = f'{policy.D4_START_MESSAGE}:revise:alternative'
    for content, profile, sequence in (
        (revision + ',old candidate text', policy.D4_PROFILE, 1),
        (revision, policy.D4_PROFILE, 2),
        (revision, policy.R6_PROFILE, 1),
    ):
        with pytest.raises(ValueError, match='Revision intent unavailable'):
            policy.revision_instructions(content, profile, sequence=sequence)
    d5 = policy.revision_instructions(f'{policy.START_MESSAGE}:revise:alternative', policy.R6_PROFILE)
    assert 'corrective approach' in d5[0]
    assert '6M' not in d5[0]

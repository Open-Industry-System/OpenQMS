from datetime import UTC, datetime, timedelta
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.tenant_transaction import TenantBinding


def test_r7_policy_does_not_read_files_until_test_tenant_is_enabled(monkeypatch):
    from app.services.agent_runtime import local_d4_text_policy, pfmea_impact_pilot

    monkeypatch.setattr(local_d4_text_policy, "_read_policy",
                        lambda path: pytest.fail("Disabled profile read a policy"))
    for enabled, runtime, tenant in (
        (False, True, "dev"), (True, False, "dev"),
        (True, True, "single"), (True, True, "prod"),
    ):
        assert pfmea_impact_pilot.load_impact_pilot("unused", enabled=enabled,
            runtime_enabled=runtime, tenant_mode=tenant) is None


def test_r7_policy_requires_exact_private_profile_and_live_installation_pins(monkeypatch):
    from app.services.agent_runtime import local_d4_text_policy, pfmea_impact_pilot
    from app.services.agent_runtime.pfmea_impact_tasks import R7_PLUGIN_KEY, R7_PROFILE

    tenant_id, installation_id = uuid4(), uuid4()
    recipient = dict(credential_ref="r5-env:R5_MODEL_CREDENTIAL_R7_TEST", kind="local", provider="openai",
        api_protocol="chat_completions", model="synthetic", base_url="http://127.0.0.1:1234/v1",
        allowed_addresses=["127.0.0.1"])
    approval_policy = {
        "schema_version": 3, "profile": R7_PROFILE, "model_recipients": [recipient],
        "tenant_id": str(tenant_id), "tenant_generation": 5, "installation_id": str(installation_id),
        "credential_epoch": 2, "plugin_version": "1.0.0",
        "expires_at": (datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
    }
    current = [approval_policy]
    monkeypatch.setattr(local_d4_text_policy, "_read_policy", lambda path: json.dumps(current[0]))

    def load():
        return pfmea_impact_pilot.load_impact_pilot("owned", enabled=True, runtime_enabled=True,
                                                  tenant_mode="dev")
    pilot = load()
    binding = TenantBinding(tenant_id, "tenant_impact", 5, "business")
    installation = dict(
        installation_id=installation_id, credential_epoch=2, plugin_version="1.0.0",
        plugin_key=R7_PLUGIN_KEY, enabled=True,
    )
    assert pilot.verify(binding, SimpleNamespace(**installation)) is pilot
    assert [value.model_dump(mode="json") for value in pilot.model_recipients] == [recipient]
    assert pilot.fingerprint() == load().fingerprint()
    for patch in (
        {"plugin_key": "openqms.controlled-d5-model"}, {"credential_epoch": 3},
        {"enabled": False}, {"plugin_version": "2.0"},
    ):
        with pytest.raises(PermissionError):
            pilot.verify(binding, SimpleNamespace(**(installation | patch)))
    with pytest.raises(PermissionError):
        pilot.verify(TenantBinding(tenant_id, "tenant_impact", 6, "business"), SimpleNamespace(**installation))

    for patch in (
        {"profile": "model_d5_proposal_r6_v1"}, {"schema_version": 1},
        {"tenant_generation": True}, {"unrecognized": "never accepted"},
        {"expires_at": "invalid"}, {"model_recipients": []}, {"model_recipients": [recipient, recipient]},
        {"model_recipients": [recipient | {"profile": R7_PROFILE}]},
        {"model_recipients": [recipient | {"kind": "cloud"}]},
        {"model_recipients": [recipient | {"allowed_addresses": ["192.0.2.1"]}]},
        {"model_recipients": [{key: value for key, value in recipient.items() if key != "api_protocol"}]},
    ):
        current[0] = approval_policy | patch
        assert load() is None
    current[0] = {key: value for key, value in approval_policy.items() if key != "model_recipients"}
    assert load() is None

"""Pi reviews a fixed, task-private operation. No business text leaves OpenQMS."""
import json

from app.config import settings
from app.services.agent import assistant_capacity, pi_agent, provider_adapter
from app.services.agent.delivery import chat_delivery
from app.services.egress_guard import with_delivery_guard
from app.services.search_budget import reserve_agent_turn

POLICY = "investigation-v1"
_CLASSIFY = (
    'Classify an authorized private investigation note. Return only {"needs_review":true} '
    'or {"needs_review":false}. Flag uncertainty, conflicting evidence, open questions '
    'or any broader impact. Do not make a business decision.'
)
_REVIEW = (
    'Review the actual scope of this investigation note. Return only {"decision":"allow"}, '
    '{"decision":"human"} or {"decision":"deny"}. Allow only traceable private preparation. '
    'Deny unauthorized or formal changes. Refer insufficient evidence or uncertainty to a human.'
)


def _unique(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("Ambiguous review")
    return values


async def assess(db, user_id, facts, guard):
    # Tenant-editable provider settings alone cannot establish a trusted reviewer.
    if not (settings.AI_RELAY_ONLY and settings.LLM_BASE_URL and settings.LLM_MODEL):
        return "unavailable", None
    binding = db.info.get("tenant_binding")
    tenant = binding.schema_name if binding else "public"
    model = None
    try:
        async with assistant_capacity.inference_slot(db.bind, tenant, user_id):
            client = await provider_adapter.build_client(db)
            if client.provider != "openai" or client.model != settings.LLM_MODEL:
                return "unavailable", None
            client.max_output_tokens = 256
            model = client.model
            await db.commit()

            async def infer(turn):
                prompt = _CLASSIFY if turn == 0 else _REVIEW
                messages = [{"role": "system", "content": prompt},
                            {"role": "user", "content": json.dumps(facts)}]
                await reserve_agent_turn(db, tenant, user_id)
                result = await with_delivery_guard(
                    guard, lambda: provider_adapter.chat_with_tools(client, messages, []),
                )
                if result.tool_calls or len(result.content) > 256:
                    raise ValueError("Invalid review")
                data = json.loads(result.content, object_pairs_hook=_unique)
                if turn == 0:
                    if not isinstance(data, dict) or set(data) != {"needs_review"} or type(data["needs_review"]) is not bool:
                        raise ValueError("Invalid classification")
                    if data["needs_review"] or not facts["support"] or facts["opposition"] or facts["follow_up"]:
                        return [{"name": "deepen_review"}]
                    return chat_delivery("clear")
                if not isinstance(data, dict) or set(data) != {"decision"} or data["decision"] not in ("allow", "deny", "human"):
                    raise ValueError("Invalid decision")
                return chat_delivery(data["decision"])

            async def deepen(_call):
                await guard()
                return False

            outcome = await pi_agent.run_agent(["deepen_review"], infer, deepen, max_turns=2, timeout=20)
            if outcome.kind == "answer" and outcome.message in ("clear", "allow", "deny", "human"):
                return outcome.message, model
    except PermissionError:
        raise
    except Exception:
        # Provider, capacity, Pi and parsing failures never confer write authority.
        # The caller rechecks the entire authorization and source before handoff.
        if not db.is_active:
            raise
    return "unavailable", model

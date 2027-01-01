"""Shared endpoint defaults and scoped NPC inference configuration."""

import json
from types import SimpleNamespace

import httpx
import pytest

from histrategy.llm.adapter import LLMAdapter, detect_provider, npc_adapter


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in (
        "OPENAI_API_BASE", "OPENAI_API_KEY", "OPENAI_API_MODEL",
        "NPC_API_BASE", "NPC_API_KEY", "NPC_API_MODEL", "HISTRATEGY_NPC_THINKING",
    ):
        monkeypatch.delenv(name, raising=False)


def test_canonical_endpoint_and_model_are_used(monkeypatch):
    monkeypatch.setenv("OPENAI_API_BASE", "https://compatible.invalid/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-key")
    monkeypatch.setenv("OPENAI_API_MODEL", "chosen-model")
    config = detect_provider()
    assert config["name"] == "openai-compatible"
    assert config["model"] == "chosen-model"
    assert config["api_base"] == "https://compatible.invalid/v1"


@pytest.mark.parametrize("invalid_name", ["OPENAI_MODEL", "LLM_MODEL", "DEEPSEEK_API_KEY"])
def test_old_or_misspelled_settings_are_not_used(monkeypatch, invalid_name):
    monkeypatch.setenv(invalid_name, "ignored-value")
    config = detect_provider()
    assert not config["model"] and not config["api_key"]
    assert config["name"] is None


def test_key_without_canonical_model_fails_clearly(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "fake-key")
    with pytest.raises(ValueError, match="OPENAI_API_MODEL is required"):
        LLMAdapter()


def test_empty_configuration_is_offline():
    assert detect_provider()["name"] is None
    assert not LLMAdapter().is_available


@pytest.mark.parametrize("method", ["chat", "chat_structured", "chat_stream"])
def test_explicit_ark_endpoint_preserves_disabled_thinking(method):
    payloads = []

    def provider(request):
        payload = json.loads(request.content)
        payloads.append(payload)
        if payload.get("stream"):
            chunk = {"choices": [{"delta": {"content": "{}"}}]}
            return httpx.Response(200, text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    adapter = LLMAdapter(api_key="fake-test-key", api_base="https://ark.cn-beijing.volces.com/api/v3", model="mock")
    adapter.client.close()
    adapter.client = httpx.Client(base_url=adapter.api_base, transport=httpx.MockTransport(provider))
    try:
        result = getattr(adapter, method)([{"role": "user", "content": "test"}])
        if method == "chat_stream":
            assert "".join(result) == "{}"
        assert payloads[0]["thinking"] == {"type": "disabled"}
    finally:
        adapter.client.close()


def test_npc_override_and_deepseek_schema_conversion(monkeypatch):
    monkeypatch.setenv("NPC_API_BASE", "https://api.deepseek.com")
    monkeypatch.setenv("NPC_API_KEY", "test-npc-key")
    monkeypatch.setenv("NPC_API_MODEL", "deepseek-flash")
    monkeypatch.setenv("HISTRATEGY_NPC_THINKING", "enabled")
    captured = []

    def handler(request):
        captured.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"candidate_id":"hold"}'}}]})

    default = LLMAdapter("shared-key", "https://ark.cn-beijing.volces.com/api/v3", "shared-model")
    try:
        with npc_adapter(default) as routed:
            assert routed.api_key == "test-npc-key"
            routed.client.close()
            routed.client = httpx.Client(base_url=routed.api_base, transport=httpx.MockTransport(handler))
            result = routed.chat_structured(
                [{"role": "user", "content": "test"}],
                response_format={"type": "json_schema", "json_schema": {
                    "name": "decision", "schema": {"properties": {"candidate_id": {"enum": ["hold"]}}},
                }},
            )
        assert routed.client.is_closed and not default.client.is_closed
        assert result == {"candidate_id": "hold"}
        assert len(captured) == 1
        (payload,) = captured
        assert payload["model"] == "deepseek-flash"
        assert payload["thinking"] == {"type": "enabled"}
        assert payload["response_format"] == {"type": "json_object"}
        assert '"enum":["hold"]' in payload["messages"][-1]["content"]
        assert default.thinking is None and default.model == "shared-model"
    finally:
        default.client.close()


def test_partial_npc_override_uses_entire_shared_profile(monkeypatch):
    monkeypatch.setenv("NPC_API_BASE", "https://api.deepseek.com")
    default = LLMAdapter()
    with npc_adapter(default) as routed:
        assert routed is default


def test_turn_collection_routes_major_npc_even_without_shared_model(monkeypatch):
    from histrategy.engine import decision_bus

    monkeypatch.setenv("NPC_API_BASE", "https://api.deepseek.com")
    monkeypatch.setenv("NPC_API_KEY", "test-npc-key")
    monkeypatch.setenv("NPC_API_MODEL", "deepseek-flash")
    slot = SimpleNamespace(faction_id="cao", has_submitted=lambda: False)
    room = SimpleNamespace(
        major_ai_slots=lambda: [slot], human_slots=lambda: [], minor_ai_slots=lambda: [],
        id="test-room", quarter_number=4, scenario="three-kingdoms",
    )
    adapters = []

    def collect(slots, world, llm, memory, results, **context):
        assert slots == [slot]
        assert llm.model == "deepseek-flash" and llm.is_available
        assert context["room_id"] == room.id and context["quarter_number"] == room.quarter_number
        adapters.append(llm)
        results["cao"] = decision_bus.DecisionResult("cao", "Hold", [], "llm")

    monkeypatch.setattr(decision_bus, "_collect_ai_decisions_parallel", collect)
    result = decision_bus.collect_all_decisions(room, SimpleNamespace(), llm=None)
    assert result["cao"].source == "llm"
    assert len(adapters) == 1 and adapters[0].client.is_closed


def test_thinking_only_npc_override_uses_ark_output_budget(monkeypatch):
    monkeypatch.setenv("HISTRATEGY_NPC_THINKING", "enabled")
    captured = []

    def handler(request):
        captured.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    default = LLMAdapter("test-key", "https://ark.cn-beijing.volces.com/api/v3", "shared-model")
    try:
        with npc_adapter(default) as routed:
            routed.client.close()
            routed.client = httpx.Client(base_url=routed.api_base, transport=httpx.MockTransport(handler))
            routed.chat_structured([{"role": "user", "content": "test"}], max_tokens=3072)
        (payload,) = captured
        assert payload["model"] == "shared-model"
        assert payload["thinking"] == {"type": "enabled"}
        assert payload["max_completion_tokens"] == 3072
        assert "max_tokens" not in payload
    finally:
        default.client.close()

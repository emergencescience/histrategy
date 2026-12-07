"""Explicit OpenAI-compatible endpoint settings override legacy presets."""

import json

import httpx
import pytest

from histrategy.llm.adapter import PROVIDER_CONFIGS, LLMAdapter, detect_provider


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in {
        "LLM_API_BASE",
        "LLM_API_KEY",
        "LLM_MODEL",
        "OPENAI_API_BASE",
        "OPENAI_API_KEY",
        "OPENAI_API_MODEL",
        "OPENAI_MODEL",
    }:
        monkeypatch.delenv(name, raising=False)
    for config in PROVIDER_CONFIGS:
        monkeypatch.delenv(config["env_key"], raising=False)
        monkeypatch.delenv(config["env_base"], raising=False)


def test_explicit_endpoint_and_model_override_provider_specific_keys(monkeypatch):
    monkeypatch.setenv("OPENAI_API_BASE", "https://compatible.invalid/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "test-explicit-key")
    monkeypatch.setenv("OPENAI_API_MODEL", "chosen-model")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-legacy-key")
    config = detect_provider()
    assert config["api_base"] == "https://compatible.invalid/v1"
    assert config["api_key"] == "test-explicit-key"
    assert config["model"] == "chosen-model"


def test_llm_aliases_keep_their_existing_precedence(monkeypatch):
    monkeypatch.setenv("LLM_API_BASE", "https://alias.invalid/v1")
    monkeypatch.setenv("LLM_API_KEY", "test-alias-key")
    monkeypatch.setenv("LLM_MODEL", "alias-model")
    monkeypatch.setenv("OPENAI_API_BASE", "https://other.invalid/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "test-other-key")
    config = detect_provider()
    assert config["model"] == "alias-model"
    assert config["api_key"] == "test-alias-key"


def test_legacy_doubao_configuration_keeps_vendor_capabilities(monkeypatch):
    monkeypatch.setenv("DOUBAO_API_KEY", "test-doubao-key")
    assert detect_provider()["name"] == "doubao"


def test_openai_model_override_without_base(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")
    monkeypatch.setenv("OPENAI_API_MODEL", "chosen-model")
    assert detect_provider()["model"] == "chosen-model"


def test_empty_example_configuration_is_offline(monkeypatch):
    monkeypatch.setenv("OPENAI_API_BASE", "https://api.openai.com/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    assert detect_provider()["name"] is None


def test_openai_model_alias_is_used_for_compatible_endpoint(monkeypatch):
    monkeypatch.setenv("OPENAI_API_BASE", "https://compatible.invalid/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "test-explicit-key")
    monkeypatch.setenv("OPENAI_MODEL", "configured-endpoint-model")
    assert detect_provider()["model"] == "configured-endpoint-model"


def test_explicit_api_model_takes_priority_over_model_alias(monkeypatch):
    monkeypatch.setenv("OPENAI_API_BASE", "https://compatible.invalid/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "test-explicit-key")
    monkeypatch.setenv("OPENAI_MODEL", "alias-model")
    monkeypatch.setenv("OPENAI_API_MODEL", "explicit-model")
    assert detect_provider()["model"] == "explicit-model"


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

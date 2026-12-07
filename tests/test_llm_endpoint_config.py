"""Only canonical OpenAI-compatible endpoint configuration is supported."""

import json

import httpx
import pytest

from histrategy.llm.adapter import LLMAdapter, detect_provider


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in ("OPENAI_API_BASE", "OPENAI_API_KEY", "OPENAI_API_MODEL"):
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

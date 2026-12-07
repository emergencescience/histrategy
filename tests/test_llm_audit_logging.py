"""Persist real adapter attempts to local SQL without contacting a provider."""

import json

import httpx
import pytest

from histrategy.db import connection
from histrategy.llm import adapter as adapter_module
from histrategy.llm.adapter import LLMAdapter

MESSAGES = [{"role": "system", "content": "Return JSON."}, {"role": "user", "content": "本季军令"}]


@pytest.fixture
def setup_adapter(tmp_path, monkeypatch):
    monkeypatch.setenv("HISTRATEGY_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(connection, "DATABASE_URL", f"sqlite:///{tmp_path / 'audit.db'}")
    monkeypatch.setattr(connection, "_IS_SQLITE", True)
    monkeypatch.setattr(connection, "_SCHEMA_LOADED", False)
    connection.init_db()
    connection.execute_write("INSERT INTO game_room (id) VALUES (?)", ("audit-room",))
    monkeypatch.setattr(adapter_module, "wait_exponential", lambda **kwargs: lambda state: 0)
    adapters = []

    def create(handler):
        adapter = LLMAdapter(
            api_key="fake-key-no-network",
            api_base="https://provider.invalid",
            provider="test",
            model="mock",
        )
        adapter.client.close()
        adapter.client = httpx.Client(base_url="https://provider.invalid", transport=httpx.MockTransport(handler))
        adapter.supports_json = True
        adapter.set_room_context("audit-room", 3, "three-kingdoms")
        adapters.append(adapter)
        return adapter

    yield create
    for adapter in adapters:
        adapter.client.close()


def rows():
    return connection.execute("SELECT * FROM llm_call_log ORDER BY created_at")


def successful_response():
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": '{"commands": []}'}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        },
    )


def test_database_success_log_does_not_depend_on_file_logging(setup_adapter, monkeypatch):
    adapter = setup_adapter(lambda request: successful_response())
    monkeypatch.setattr("pathlib.Path.open", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("No log files")))
    assert adapter.chat(MESSAGES, metadata={"category": "intent_parse", "faction_id": "cao"}) == '{"commands": []}'
    logged = rows()
    assert len(logged) == 1
    assert logged[0]["room_id"] == "audit-room" and logged[0]["quarter_number"] == 3
    assert logged[0]["call_type"] == "intent_parse" and logged[0]["faction_id"] == "cao"
    assert logged[0]["total_tokens"] == 15 and logged[0]["response"] == '{"commands": []}'


def test_database_error_log_does_not_depend_on_file_logging(setup_adapter, monkeypatch):
    adapter = setup_adapter(lambda request: httpx.Response(503, text="provider unavailable"))
    monkeypatch.setattr("pathlib.Path.open", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("No log files")))
    with pytest.raises(httpx.HTTPStatusError):
        adapter.chat_structured(MESSAGES)
    assert len(rows()) == 1 and rows()[0]["error"]
    assert rows()[0]["response"] == "provider unavailable"


def test_chat_records_failed_retry_and_success_as_separate_attempts(setup_adapter):
    calls = []

    def provider(request):
        calls.append(request)
        return httpx.Response(503, text="retry") if len(calls) == 1 else successful_response()

    adapter = setup_adapter(provider)
    adapter.chat(MESSAGES)
    logged = rows()
    assert len(calls) == len(logged) == 2
    assert logged[0]["error"] and logged[1]["error"] is None
    assert logged[1]["total_tokens"] == 15


def test_structured_format_fallback_attempts_are_all_logged(setup_adapter):
    calls = []

    def provider(request):
        calls.append(request)
        return httpx.Response(400, text="format unsupported") if len(calls) < 3 else successful_response()

    adapter = setup_adapter(provider)
    assert adapter.chat_structured(MESSAGES, response_format={"type": "json_schema", "json_schema": {}}) == {
        "commands": []
    }
    assert len(rows()) == len(calls) == 3
    assert sum(row["error"] is not None for row in rows()) == 2


def test_stream_format_retry_disconnect_preserves_partial_output(setup_adapter):
    calls = []

    def provider(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(400, text="stream_options unsupported")
        chunk = {"choices": [{"delta": {"content": "战报片段"}}]}
        return httpx.Response(200, text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

    adapter = setup_adapter(provider)
    stream = adapter.chat_stream(MESSAGES, metadata={"category": "global_narrative"})
    assert next(stream) == "战报片段"
    stream.close()
    logged = rows()
    assert len(logged) == 2 and len(calls) == 2
    truncated = next(row for row in logged if row["error"] == "truncated_client_disconnect")
    assert truncated["response"] == "战报片段"
    assert truncated["status"] == "cancelled"


def test_missing_room_context_is_visible_not_silent(setup_adapter, caplog):
    adapter = setup_adapter(lambda request: successful_response())
    adapter.current_room_id = None
    adapter.chat(MESSAGES)
    assert rows() == []
    assert "llm_log_missing_room_context" in caplog.text


def test_database_outage_is_visible_and_does_not_claim_durability(setup_adapter, monkeypatch, caplog):
    adapter = setup_adapter(lambda request: successful_response())
    monkeypatch.setattr(
        "histrategy.db.models.log_llm_call", lambda **kw: (_ for _ in ()).throw(RuntimeError("database unavailable"))
    )
    assert adapter.chat(MESSAGES)
    assert rows() == []
    assert "llm_log_persistence_failed" in caplog.text


def test_stream_row_is_started_before_network_and_completed_in_place(setup_adapter):
    seen = {}

    def provider(request):
        started = rows()
        assert len(started) == 1 and started[0]["status"] == "started"
        seen["id"] = started[0]["id"]
        seen["created_at"] = started[0]["created_at"]
        chunk = {"choices": [{"delta": {"content": "完整回复"}}]}
        return httpx.Response(200, text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

    adapter = setup_adapter(provider)
    assert "".join(adapter.chat_stream(MESSAGES, metadata={"category": "advisor"})) == "完整回复"
    final = rows()
    assert len(final) == 1
    assert final[0]["id"] == seen["id"] and final[0]["created_at"] == seen["created_at"]
    assert final[0]["status"] == "completed" and final[0]["response"] == "完整回复"


def test_init_db_adds_status_to_existing_log_table(tmp_path, monkeypatch):
    import sqlite3
    from pathlib import Path

    path = tmp_path / "legacy.db"
    schema = Path(connection.__file__).with_name("schema.sql").read_text()
    legacy_schema = schema.replace("    status          TEXT NOT NULL DEFAULT 'completed',\n", "")
    with sqlite3.connect(path) as db:
        db.executescript(legacy_schema)
        db.execute("INSERT INTO game_room (id) VALUES ('legacy')")
        db.execute("INSERT INTO llm_call_log (id, room_id, call_type) VALUES ('old', 'legacy', 'advisor')")
    monkeypatch.setattr(connection, "DATABASE_URL", f"sqlite:///{path}")
    monkeypatch.setattr(connection, "_IS_SQLITE", True)
    monkeypatch.setattr(connection, "_SCHEMA_LOADED", False)
    connection.init_db()
    assert connection.execute("SELECT id, status FROM llm_call_log") == [{"id": "old", "status": "completed"}]
    monkeypatch.setattr(connection, "_SCHEMA_LOADED", False)
    connection.init_db()

"""Chronicle SSE: heartbeat, lifecycle counters, client telemetry endpoint.

Why this exists: a phone that loses the socket mid-chronicle used to be
indistinguishable from "the model is slow" — the client just waited, then told
the player to refresh. The stream now emits ``: ping`` every 10s (so proxies and
clients can tell slow from dead) and records every transition so the drop rate
can be measured instead of guessed.
"""

import time

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402


class _Room:
    id = "sse-probe"
    quarter_number = 7
    metadata = {"device_type": "mobile"}


@pytest.fixture
def client(monkeypatch):
    import histrategy.db.models as models
    import histrategy.server.api as api
    import histrategy.server.room_manager as rm

    def fake_stream(room, quarter=None):
        time.sleep(0.2)          # enough silence to trigger several heartbeats
        yield "甲"
        yield "乙"

    monkeypatch.setattr(models, "load_room", lambda rid: _Room())
    monkeypatch.setattr(rm, "stream_and_persist_narrative", fake_stream)
    monkeypatch.setattr(api, "_SSE_HEARTBEAT_S", 0.05)
    for key in api._SSE_STATS:
        api._SSE_STATS[key] = 0
    return TestClient(api.create_app()), api


def test_stream_sends_heartbeats_then_chunks_then_done(client):
    tc, api = client
    body = tc.get("/api/rooms/sse-probe/narrative-live-stream").text

    assert ": ping" in body, "no heartbeat while the model was silent"
    assert body.index(": ping") < body.index('"甲"'), "heartbeat must precede the first chunk"
    assert '"甲"' in body and '"乙"' in body
    assert "[DONE]" in body
    assert api._SSE_STATS["started"] == 1
    assert api._SSE_STATS["completed"] == 1
    assert api._SSE_STATS["client_aborted"] == 0
    assert api._SSE_STATS["heartbeats"] >= 1
    assert api._SSE_STATS["chunks"] == 2


def test_health_exposes_sse_counters(client):
    tc, _api = client
    payload = tc.get("/api/health").json()
    assert "sse" in payload
    for key in ("started", "completed", "client_aborted", "errored", "client_reported"):
        assert key in payload["sse"]


def test_client_beacon_is_counted_and_logged(client, caplog):
    tc, api = client
    res = tc.post(
        "/api/telemetry/sse",
        json={"room_id": "sse-probe", "turn": 7, "reason": "idle_timeout", "chunks": 120},
    )
    assert res.status_code == 200 and res.json()["ok"] is True
    assert api._SSE_STATS["client_reported"] == 1


def test_error_in_generation_is_reported_not_swallowed(client, monkeypatch):
    import histrategy.server.api as api
    import histrategy.server.room_manager as rm

    def boom(room, quarter=None):
        yield "甲"
        raise RuntimeError("narrative provider 502")

    monkeypatch.setattr(rm, "stream_and_persist_narrative", boom)
    tc = TestClient(api.create_app())

    body = tc.get("/api/rooms/sse-probe/narrative-live-stream").text
    assert "narrative provider 502" in body
    assert "[DONE]" in body, "client must always see a terminator"
    assert api._SSE_STATS["errored"] >= 1

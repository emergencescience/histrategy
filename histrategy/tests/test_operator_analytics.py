"""Admin analytics: ADMIN-only fail-closed auth, redacted drill-down, audit rows.

The overview aggregates rooms/turns/events/LLM latency for a creation
window. Latency must come from server-side ``llm_call_log`` (recorded by
``LLMAdapter``), never from a browser timing reading. The room drill-down
must never leak host/occupant ids, narratives, or LLM prompts.

Authorization is limited to the orchestrator's ADMIN role
(``UserRole.ADMIN == "admin"``), injected by the trusted proxy as
``X-User-Role``. There is no OPERATOR role and no user-id allowlist.
"""

import datetime as _dt
import json
import uuid

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture
def app_client(monkeypatch):
    monkeypatch.setenv("HISTRATEGY_OPERATOR_TOKEN", "s3cret-token")
    # The trusted-proxy channel is opt-in: a deployment must explicitly say
    # "the peer in front of me injects X-User-Id". Without it, a forged
    # X-User-Id / X-User-Role headers are ignored (see
    # test_forged_proxy_headers_are_ignored_without_opt_in).
    monkeypatch.setenv("HISTRATEGY_OPERATOR_TRUST_PROXY_USER_ID", "1")
    import histrategy.server.api as api

    # Simulate the same-host/private-network orchestrator proxy. The default
    # TestClient peer ("testclient") is deliberately not trusted.
    return TestClient(api.create_app(), client=("10.0.0.5", 50000))


def _iso(days_ago: int) -> str:
    day = _dt.datetime.now(_dt.timezone.utc).date() - _dt.timedelta(days=days_ago)
    return f"{day.isoformat()}T08:00:00+00:00"


def _seed_room(
    room_id: str,
    quarters: int,
    *,
    days_ago: int = 1,
    scenario: str = "three-kingdoms",
    public: int = 0,
) -> None:
    from histrategy.db.connection import execute_write

    execute_write(
        "INSERT INTO game_room (id, scenario, quarter_number, is_public, host_user_id, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (room_id, scenario, quarters, public, "host-secret-user", _iso(days_ago), _iso(days_ago)),
    )
    for q in range(1, quarters + 1):
        execute_write(
            "INSERT INTO quarter_turn (id, room_id, quarter_number, year, season, state_changes, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                uuid.uuid4().hex,
                room_id,
                q,
                208,
                "春",
                json.dumps(
                    {
                        "faction_stats": {
                            "cao": {"troops": 100 * q, "treasury": 50 * q, "morale": 60},
                            "shu": {"troops": 90 * q, "treasury": 40 * q, "morale": 55},
                        }
                    }
                ),
                _iso(days_ago),
            ),
        )


def _seed_event(room_id: str, event: str, faction: str = "cao") -> None:
    from histrategy.db.connection import execute_write

    execute_write(
        "INSERT INTO event_tracks (id, room_id, faction_id, quarter_number, event, text_len, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (uuid.uuid4().hex, room_id, faction, 1, event, 25, _iso(1)),
    )


def _seed_llm(room_id: str, latency_ms: int, status: str = "completed") -> None:
    from histrategy.db.connection import execute_write

    execute_write(
        "INSERT INTO llm_call_log (id, room_id, quarter_number, call_type, latency_ms, status, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (uuid.uuid4().hex, room_id, 1, "narrative", latency_ms, status, _iso(1)),
    )


ADMIN = {"X-User-Id": "admin-1", "X-User-Role": "admin"}
# Historical alias kept only so older assertions below stay readable.
OP = ADMIN
TOKEN = {"X-Operator-Token": "s3cret-token"}


def test_overview_rejects_anonymous_and_non_admin(app_client):
    assert app_client.get("/api/operator/histrategy/overview").status_code == 403
    # Signed-in but not ADMIN: no role header, or a non-admin role.
    assert app_client.get("/api/operator/histrategy/overview", headers={"X-User-Id": "someone-else"}).status_code == 403
    assert app_client.get(
        "/api/operator/histrategy/overview",
        headers={"X-User-Id": "someone-else", "X-User-Role": "moderator"},
    ).status_code == 403
    assert app_client.get(
        "/api/operator/histrategy/overview",
        headers={"X-User-Id": "someone-else", "X-User-Role": "article_author"},
    ).status_code == 403
    assert app_client.get("/api/operator/histrategy/overview", headers={"X-Operator-Token": "wrong"}).status_code == 403


def test_overview_aggregates_rooms_turns_events_and_latency(app_client):
    _seed_room("op-room-a", 12, public=1)
    _seed_room("op-room-b", 3)
    _seed_room("op-room-old", 40, days_ago=90)  # outside the 30d window
    _seed_event("op-room-a", "send_button")
    _seed_event("op-room-a", "enter_key")
    _seed_event("op-room-b", "advisor_button", faction="shu")
    _seed_llm("op-room-a", 1000)
    _seed_llm("op-room-a", 3000)
    _seed_llm("op-room-b", 9000, status="failed")

    res = app_client.get("/api/operator/histrategy/overview?days=30", headers=OP)
    assert res.status_code == 200, res.text
    body = res.json()
    kpis = body["kpis"]
    assert kpis["rooms_created"] == 2
    assert kpis["active_rooms"] == 2
    assert kpis["total_turns"] == 15
    assert kpis["p50_turns"] == 7.5
    assert kpis["p90_turns"] == 11.1
    assert kpis["public_ratio"] == 0.5
    assert kpis["distinct_hosts"] == 1
    assert kpis["total_events"] == 3
    assert kpis["llm_calls"] == 3
    assert kpis["llm_p50_ms"] == 2000
    assert kpis["llm_p95_ms"] == 2900
    assert body["survival"]["thresholds"][0] == 1
    assert body["survival"]["ratios"][0] == 1.0
    assert {e["event"] for e in body["events"]} == {"send_button", "enter_key", "advisor_button"}
    assert sum(body["daily"]["rooms_created"]) == 2
    assert sum(body["daily"]["turns"]) == 15

    # Audit row written for the successful read.
    from histrategy.db.connection import execute

    rows = execute("SELECT actor, action FROM operator_audit_log WHERE action = 'overview'")
    assert any(r["actor"] == "admin-1" for r in rows)


def test_overview_accepts_operator_token(app_client):
    res = app_client.get("/api/operator/histrategy/overview?days=7", headers=TOKEN)
    assert res.status_code == 200, res.text
    assert res.json()["range_days"] == 7


def test_admin_role_value_is_case_insensitive(app_client):
    res = app_client.get(
        "/api/operator/histrategy/overview?days=7",
        headers={"X-User-Id": "admin-1", "X-User-Role": "Admin"},
    )
    assert res.status_code == 200, res.text


def test_room_detail_is_redacted_and_metric_shaped(app_client):
    _seed_room("op-room-secret", 3)
    _seed_event("op-room-secret", "send_button")

    res = app_client.get("/api/operator/histrategy/rooms/op-room-secret", headers=OP)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["room_ref"] != "op-room-secret"
    assert len(body["room_ref"]) == 12
    assert body["turns_total"] == 3
    assert body["metrics"]["cao"]["troops"] == [100, 200, 300]
    assert body["metrics"]["shu"]["treasury"] == [40, 80, 120]
    assert body["turn_labels"] == ["Q1", "Q2", "Q3"]

    payload = json.dumps(body)
    assert "host-secret-user" not in payload
    assert "op-room-secret" not in payload

    missing = app_client.get("/api/operator/histrategy/rooms/nope", headers=OP)
    assert missing.status_code == 404
    forbidden = app_client.get("/api/operator/histrategy/rooms/op-room-secret")
    assert forbidden.status_code == 403


def test_telemetry_accepts_legacy_faction_field(app_client):
    res = app_client.post(
        "/api/telemetry/event",
        json={"room_id": "evt-faction-compat", "faction": "cao", "event": "send_button", "text_len": 12},
    )
    assert res.status_code == 200 and res.json()["ok"] is True

    from histrategy.db.connection import execute

    rows = execute("SELECT faction_id FROM event_tracks WHERE room_id = ?", ("evt-faction-compat",))
    assert rows and rows[0]["faction_id"] == "cao"


def test_forged_proxy_headers_are_ignored_without_opt_in(app_client, monkeypatch):
    """A direct caller forging identity headers must not become an ADMIN.

    The overview endpoint is also reachable without the orchestrator proxy
    (e.g. a misconfigured port), where anyone can set X-User-Id and
    X-User-Role: admin. Without HISTRATEGY_OPERATOR_TRUST_PROXY_USER_ID=1 the
    headers are ignored and only the internal token channel remains.
    """
    monkeypatch.delenv("HISTRATEGY_OPERATOR_TRUST_PROXY_USER_ID", raising=False)
    forged = app_client.get(
        "/api/operator/histrategy/overview", headers=ADMIN
    )
    assert forged.status_code == 403
    # The token channel still works without the proxy opt-in.
    ok = app_client.get(
        "/api/operator/histrategy/overview?days=7", headers={"X-Operator-Token": "s3cret-token"}
    )
    assert ok.status_code == 200, ok.text


def test_public_peer_cannot_use_proxy_channel(app_client):
    """Even with the opt-in, a public direct peer is never trusted."""
    from histrategy.server.operator_analytics import is_trusted_proxy_peer, require_admin

    assert is_trusted_proxy_peer("127.0.0.1") is True
    assert is_trusted_proxy_peer("10.0.0.5") is True
    assert is_trusted_proxy_peer("8.8.8.8") is False
    assert is_trusted_proxy_peer("") is False

    with pytest.raises(Exception) as excinfo:
        require_admin("admin-1", "admin", "", "8.8.8.8")
    assert getattr(excinfo.value, "status_code", None) == 403

    # A trusted peer without the admin role is still rejected.
    with pytest.raises(Exception) as excinfo:
        require_admin("admin-1", "moderator", "", "10.0.0.5")
    assert getattr(excinfo.value, "status_code", None) == 403

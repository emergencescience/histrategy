"""Service-key-protected game analytics and redacted room drill-down tests."""

import datetime as _dt
import json
import uuid

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture
def app_client(monkeypatch, tmp_path):
    monkeypatch.setenv("HISTRATEGY_PROXY_KEY", "s3cret-token")
    import histrategy.db.connection as connection

    monkeypatch.setattr(connection, "DATABASE_URL", f"sqlite:///{tmp_path / 'histrategy.db'}")
    monkeypatch.setattr(connection, "_IS_SQLITE", True)
    monkeypatch.setattr(connection, "_SCHEMA_LOADED", False)
    from histrategy.server.api import create_app

    return TestClient(create_app())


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
    for quarter in range(1, quarters + 1):
        execute_write(
            "INSERT INTO quarter_turn (id, room_id, quarter_number, year, season, state_changes, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                uuid.uuid4().hex,
                room_id,
                quarter,
                208,
                "春",
                json.dumps(
                    {
                        "faction_stats": {
                            "cao": {"troops": 100 * quarter, "treasury": 50 * quarter, "morale": 60},
                            "shu": {"troops": 90 * quarter, "treasury": 40 * quarter, "morale": 55},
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


PROXY_KEY = {"X-Histrategy-Proxy-Key": "s3cret-token"}


def test_analytics_fails_closed_for_missing_or_invalid_service_key(app_client, monkeypatch):
    overview = "/api/operator/histrategy/overview"
    assert app_client.get(overview).status_code == 403
    assert app_client.get(overview, headers={"X-Histrategy-Proxy-Key": "wrong"}).status_code == 403

    # Identity headers are not an authorization path in Histrategy.
    assert app_client.get(
        overview,
        headers={"X-User-Id": "admin-1", "X-User-Role": "admin"},
    ).status_code == 403

    monkeypatch.delenv("HISTRATEGY_PROXY_KEY", raising=False)
    assert app_client.get(overview, headers=PROXY_KEY).status_code == 403

    monkeypatch.setenv("HISTRATEGY_PROXY_KEY", "   ")
    assert app_client.get(overview, headers={"X-Histrategy-Proxy-Key": "   "}).status_code == 403


def test_valid_service_key_can_read_overview_and_room_detail(app_client):
    _seed_room("proxy-room", 2)
    response = app_client.get("/api/operator/histrategy/overview?days=7", headers=PROXY_KEY)
    assert response.status_code == 200, response.text
    assert response.json()["range_days"] == 7

    detail = app_client.get("/api/operator/histrategy/rooms/proxy-room", headers=PROXY_KEY)
    assert detail.status_code == 200, detail.text


def test_overview_aggregates_game_metrics_events_and_llm_latency(app_client):
    _seed_room("op-room-a", 12, public=1)
    _seed_room("op-room-b", 3)
    _seed_room("op-room-old", 40, days_ago=90)
    _seed_event("op-room-a", "send_button")
    _seed_event("op-room-a", "enter_key")
    _seed_event("op-room-b", "advisor_button", faction="shu")
    _seed_llm("op-room-a", 1000)
    _seed_llm("op-room-a", 3000)
    _seed_llm("op-room-b", 9000, status="failed")

    response = app_client.get("/api/operator/histrategy/overview?days=30", headers=PROXY_KEY)
    assert response.status_code == 200, response.text
    body = response.json()
    kpis = body["kpis"]
    assert kpis["rooms_created"] == 2
    assert kpis["active_rooms"] == 2
    assert kpis["total_turns"] == 15
    assert kpis["avg_turns"] == 7.5
    assert kpis["p50_turns"] == 7.5
    assert kpis["total_events"] == 3
    assert kpis["llm_calls"] == 3
    assert kpis["llm_p50_ms"] == 2000
    assert kpis["llm_p95_ms"] == 2900
    assert {event["event"] for event in body["events"]} == {"send_button", "enter_key", "advisor_button"}
    assert {entry["scenario"] for entry in body["scenarios"]} == {"three-kingdoms"}
    assert sum(body["daily"]["rooms_created"]) == 2
    assert sum(body["daily"]["turns"]) == 15

    # User-level, role-level, and over-complex cohorts are not in the contract.
    payload = json.dumps(body)
    for removed_field in ("host_user_id", "distinct_hosts", "survival", "factions", "user_id", "user_role"):
        assert removed_field not in payload
    assert "host-secret-user" not in payload


def test_room_detail_is_redacted_and_contains_only_game_metrics(app_client):
    _seed_room("op-room-secret", 3)
    _seed_event("op-room-secret", "send_button")

    response = app_client.get("/api/operator/histrategy/rooms/op-room-secret", headers=PROXY_KEY)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["room_ref"] != "op-room-secret"
    assert len(body["room_ref"]) == 12
    assert body["turns_total"] == 3
    assert body["metrics"]["cao"]["troops"] == [100, 200, 300]
    assert body["metrics"]["shu"]["treasury"] == [40, 80, 120]
    assert body["turn_labels"] == ["Q1", "Q2", "Q3"]

    payload = json.dumps(body)
    assert "host-secret-user" not in payload
    assert "op-room-secret" not in payload
    assert "host_user_id" not in payload

    missing = app_client.get("/api/operator/histrategy/rooms/nope", headers=PROXY_KEY)
    assert missing.status_code == 404
    assert app_client.get("/api/operator/histrategy/rooms/op-room-secret").status_code == 403


def test_analytics_sql_never_reads_host_user_id_or_returns_account_identifiers(app_client, monkeypatch):
    _seed_room("sql-room-private", 1)
    _seed_event("sql-room-private", "send_button")
    import histrategy.db.connection as connection

    statements: list[str] = []
    original_execute = connection.execute

    def record_execute(sql, params=()):
        statements.append(sql)
        return original_execute(sql, params)

    monkeypatch.setattr(connection, "execute", record_execute)
    overview = app_client.get("/api/operator/histrategy/overview", headers=PROXY_KEY)
    detail = app_client.get("/api/operator/histrategy/rooms/sql-room-private", headers=PROXY_KEY)
    assert overview.status_code == detail.status_code == 200
    assert statements
    assert all("host_user_id" not in statement.lower() for statement in statements)

    combined = json.dumps({"overview": overview.json(), "detail": detail.json()})
    assert "host-secret-user" not in combined
    assert "sql-room-private" not in combined
    assert "user_id" not in combined
    assert "user_role" not in combined


def test_legacy_audit_table_is_removed_and_never_recreated(monkeypatch):
    import histrategy.db.connection as connection
    from histrategy.server import operator_analytics

    if not connection._IS_SQLITE:
        pytest.skip("SQLite catalog assertion; PostgreSQL migration uses the same DROP TABLE IF EXISTS")

    connection.execute_write("CREATE TABLE IF NOT EXISTS operator_audit_log (id TEXT PRIMARY KEY)")
    monkeypatch.setattr(connection, "_SCHEMA_LOADED", False)
    connection.init_db()

    tables = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?",
        ("operator_audit_log",),
    )
    assert tables == []
    assert "operator_audit_log" not in connection._load_schema()
    assert not hasattr(operator_analytics, "audit")


def test_telemetry_accepts_legacy_faction_field(app_client):
    response = app_client.post(
        "/api/telemetry/event",
        json={"room_id": "evt-faction-compat", "faction": "cao", "event": "send_button", "text_len": 12},
    )
    assert response.status_code == 200 and response.json()["ok"] is True

    from histrategy.db.connection import execute

    rows = execute("SELECT faction_id FROM event_tracks WHERE room_id = ?", ("evt-faction-compat",))
    assert rows and rows[0]["faction_id"] == "cao"

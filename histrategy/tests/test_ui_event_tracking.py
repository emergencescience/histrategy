"""UI event tracking: which affordance the player actually used.

Enter used to send the decision, so a free-text turn and an "Enter was the
shortest path" turn produced identical rows in quarter_turn. This table is the
only way to tell "players prefer writing" from "Enter was bound to send".
"""

import uuid

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture
def app_client():
    import histrategy.server.api as api

    return TestClient(api.create_app())


def test_event_row_is_persisted_with_server_side_device(app_client):
    from histrategy.db.connection import execute

    room_id = f"evt-{uuid.uuid4().hex[:8]}"
    res = app_client.post(
        "/api/telemetry/event",
        json={
            "room_id": room_id,
            "faction_id": "cao",
            "quarter_number": 7,
            "event": "enter_key",
            "text_len": 42,
            "lang": "zh",
            "meta": {"advisor_first": False},
        },
        headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)"},
    )
    assert res.status_code == 200 and res.json()["ok"] is True

    rows = execute(
        "SELECT event, text_len, device, lang, quarter_number FROM event_tracks WHERE room_id = ?",
        (room_id,),
    )
    assert len(rows) == 1
    row = rows[0]
    assert row["event"] == "enter_key"
    assert row["text_len"] == 42
    assert row["device"] == "mobile"      # derived from UA, not trusted from the body
    assert row["lang"] == "zh"
    assert row["quarter_number"] == 7


def test_event_keeps_button_and_key_apart(app_client):
    from histrategy.db.connection import execute

    room_id = f"evt-{uuid.uuid4().hex[:8]}"
    for event in ("advisor_button", "send_button", "enter_key", "card_top"):
        assert app_client.post(
            "/api/telemetry/event",
            json={"room_id": room_id, "event": event},
        ).json()["ok"] is True

    rows = execute("SELECT event FROM event_tracks WHERE room_id = ?", (room_id,))
    assert sorted(r["event"] for r in rows) == ["advisor_button", "card_top", "enter_key", "send_button"]


def test_missing_event_is_rejected_without_raising(app_client):
    res = app_client.post("/api/telemetry/event", json={"room_id": "x"})
    assert res.status_code == 200
    assert res.json()["ok"] is False


def test_garbage_body_does_not_break_the_endpoint(app_client):
    res = app_client.post(
        "/api/telemetry/event",
        json={"room_id": "x" * 500, "event": "send_button", "text_len": "not-a-number", "meta": object.__name__},
    )
    assert res.status_code == 200 and res.json()["ok"] is True

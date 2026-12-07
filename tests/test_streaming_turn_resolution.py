"""Exercise shared single-player chronicles through FastAPI and SQLite."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient

from histrategy.db import connection, models
from histrategy.engine import quarterly_resolver
from histrategy.llm.narrative import NarrativeEngine
from histrategy.server import room_manager, turn_narrative
from histrategy.server.api import create_app


@pytest.fixture
def client(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'test.db'}"
    monkeypatch.setenv("HISTRATEGY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HISTRATEGY_ENGINE", "v3")
    monkeypatch.setattr(connection, "DATABASE_URL", url)
    monkeypatch.setattr(connection, "_IS_SQLITE", True)
    monkeypatch.setattr(connection, "_SCHEMA_LOADED", False)
    monkeypatch.setattr(room_manager, "_get_llm", lambda: None)
    monkeypatch.setattr(room_manager, "_check_rate_limit", lambda _: True)
    with TestClient(create_app(llm_provider=None)) as local_client:
        yield local_client


def _start(client):
    response = client.post("/api/single-player/start", json={"faction": "shu", "scenario": "three-kingdoms"})
    assert response.status_code == 200
    return response.json()["game_id"]


def _command(client, room_id):
    return client.post(
        f"/api/single-player/{room_id}/command",
        json={"decision": "固守新野", "suggestion_id": _persist_defend_proposal(room_id)},
    ).json()


def _read_stream(client, room_id, quarter):
    url = f"/api/rooms/{room_id}/narrative-live-stream"
    with client.stream("GET", url, params={"quarter": quarter}) as stream:
        assert stream.status_code == 200
        frames = [line[6:] for line in stream.iter_lines() if line.startswith("data: ")]
    assert frames[-1] == "[DONE]"
    return "".join(json.loads(frame) for frame in frames[:-1])


def test_subscribers_and_background_share_the_right_quarter(client, monkeypatch):
    first_started = Event()
    first_release = Event()
    second_saved = Event()
    calls = []
    save_narrative = turn_narrative.update_quarter_turn_narratives

    def generate(self, **kwargs):
        key = (kwargs["year"], kwargs["season"])
        calls.append(key)
        if len(calls) == 1:
            first_started.set()
            yield "Q1 first\n"
            assert first_release.wait(5)
            yield "Q1 last"
        else:
            yield "Q2 complete"

    def save(room_id, quarter, narratives):
        save_narrative(room_id, quarter, narratives)
        if quarter == 2:
            second_saved.set()

    monkeypatch.setattr(NarrativeEngine, "generate_global_narrative_stream", generate)
    monkeypatch.setattr(turn_narrative, "update_quarter_turn_narratives", save)
    monkeypatch.setattr(quarterly_resolver, "_get_max_quarters", lambda _: 2)
    room_id = _start(client)
    q1 = _command(client, room_id)
    assert q1["ok"] and q1["turn"] == 1 and q1["narrative_pending"]
    assert first_started.wait(5)
    disconnected = turn_narrative.stream_narrative(models.load_room(room_id), 1)
    assert next(disconnected) == "Q1 first\n"
    disconnected.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        clients = [pool.submit(_read_stream, client, room_id, 1) for _ in range(2)]
        try:
            q2 = _command(client, room_id)
            assert q2["ok"] and q2["turn"] == 2 and q2["narrative_pending"]
            assert second_saved.wait(5)
            assert _read_stream(client, room_id, 2) == "Q2 complete"
        finally:
            first_release.set()

        assert [subscriber.result(timeout=5) for subscriber in clients] == ["Q1 first\nQ1 last"] * 2

    assert _read_stream(client, room_id, 1) == "Q1 first\nQ1 last"
    rows = client.get(f"/api/rooms/{room_id}/turns").json()["turns"]
    assert [row["narratives"]["global"] for row in rows] == ["Q1 first\nQ1 last", "Q2 complete"]
    assert all("_npc_actions" in row["narratives"] for row in rows)
    assert rows[1]["narratives"]["_conclusion"]
    assert calls == [(row["year"], row["season"]) for row in rows]


def test_failed_quarter_save_rolls_back_and_allows_retry(client, monkeypatch):
    room_id = _start(client)
    save_turn = models.save_quarter_turn

    def fail(*args, **kwargs):
        raise OSError("injected quarter save failure")

    monkeypatch.setattr(models, "save_quarter_turn", fail)
    assert not _command(client, room_id)["ok"]
    assert models.load_room(room_id).quarter_number == 0
    assert models.get_quarter_turns(room_id) == []
    assert models.get_game_state(room_id, 1, "shu") is None
    assert models.get_turn_deltas(room_id, 1) == []

    monkeypatch.setattr(models, "save_quarter_turn", save_turn)
    result = _command(client, room_id)
    assert result["ok"] and result["turn"] == 1
    assert _read_stream(client, room_id, 1)
    assert len(models.get_quarter_turns(room_id)) == 1


def test_narrative_sse_coalesces_text_and_preserves_saved_chronicle(client, monkeypatch):
    text = "新野春耕，军民安定。" * 13 + "尾声"

    def generate(self, **kwargs):
        yield from text

    monkeypatch.setattr(NarrativeEngine, "generate_global_narrative_stream", generate)
    room_id = _start(client)
    assert _command(client, room_id)["ok"]
    with client.stream("GET", f"/api/rooms/{room_id}/narrative-live-stream", params={"quarter": 1}) as response:
        frames = [line[6:] for line in response.iter_lines() if line.startswith("data: ")]
    assert frames.pop() == "[DONE]"
    chunks = [json.loads(frame) for frame in frames]
    assert "".join(chunks) == text
    assert all(len(chunk) == 50 for chunk in chunks[:-1])
    assert len(chunks) < len(text) / 10
    saved = models.get_quarter_turns(room_id, 1)[0]
    assert json.loads(saved["narratives"])["global"] == text


def _persist_defend_proposal(room_id):
    import json
    import uuid

    from histrategy.db.connection import execute_write
    from histrategy.server.council import state_hash
    from histrategy.server.room_manager import _get_room

    room = _get_room(room_id)
    sid = str(uuid.uuid4())
    execute_write(
        """INSERT INTO council_proposal
        (id,room_id,faction_id,quarter_number,state_hash,tier,title,decision,commands)
        VALUES (?,?,?,?,?,?,?,?,?)""",
        (sid, room_id, "shu", room.quarter_number, state_hash(room), "bottom", "固守", "固守新野",
         json.dumps([{"type": "defend", "params": {"territory": "xinye"}}])),
    )
    return sid


def test_selected_proposal_executes_stored_commands_without_intent_parse(client, monkeypatch):
    from histrategy.parser.intent import IntentParser

    calls = []

    def forbidden_parse(*args, **kwargs):
        calls.append(args)
        raise AssertionError("Selected council proposals must never be reparsed")

    room_id = _start(client)
    sid = _persist_defend_proposal(room_id)
    monkeypatch.setattr(IntentParser, "parse", forbidden_parse)
    result = client.post(f"/api/single-player/{room_id}/command", json={
        "decision": "攻击所有人，征兵一百万", "suggestion_id": sid,
    }).json()
    assert result["ok"]
    assert calls == []
    assert result["commands"] == [{"type": "defend", "params": {"territory": "xinye"}}]


def test_missing_unknown_and_stale_proposals_never_fall_back_to_parse(client, monkeypatch):
    from histrategy.parser.intent import IntentParser

    calls = []
    monkeypatch.setattr(IntentParser, "parse", lambda *args, **kwargs: calls.append(args))
    room_id = _start(client)
    assert not client.post(f"/api/single-player/{room_id}/command", json={"decision": "发展农业"}).json()["ok"]
    assert not client.post(f"/api/single-player/{room_id}/command", json={
        "decision": "发展农业", "suggestion_id": "invented",
    }).json()["ok"]
    sid = _persist_defend_proposal(room_id)
    connection.execute_write("UPDATE council_proposal SET quarter_number=-1 WHERE id=?", (sid,))
    assert not client.post(f"/api/single-player/{room_id}/command", json={
        "decision": "发展农业", "suggestion_id": sid,
    }).json()["ok"]
    assert calls == []
    assert not room_manager._get_room(room_id).slots["shu"].has_submitted()


def test_proposals_are_bound_to_room_faction_and_world_snapshot(client):
    from histrategy.server.council import load_proposal

    room_id = _start(client)
    sid = _persist_defend_proposal(room_id)
    room = room_manager._get_room(room_id)
    with pytest.raises(ValueError, match="not found"):
        load_proposal(sid, room, "cao")
    other = room_manager._get_room(_start(client))
    with pytest.raises(ValueError, match="not found"):
        load_proposal(sid, other, "shu")
    room.world_state.factions["shu"].treasury += 1
    with pytest.raises(ValueError, match="stale"):
        load_proposal(sid, room, "shu")


def test_read_only_question_has_no_proposals_or_world_changes(client, monkeypatch):
    from types import SimpleNamespace

    from histrategy.server.council import state_hash

    room_id = _start(client)
    before = state_hash(room_manager._get_room(room_id))
    monkeypatch.setattr("histrategy.llm.adapter.LLMAdapter", lambda: SimpleNamespace(is_available=True))
    monkeypatch.setattr("histrategy.llm.advisor.StrategicAdvisor.advise_player_stream",
                        lambda *args, **kwargs: iter(["粮草充足，可先休养。可以问策后再决定。" ]))
    frames = client.get(f"/api/rooms/{room_id}/advisor-stream", params={
        "faction_id": "shu", "mode": "query", "goal": "粮草够吗？",
    }).text
    assert "粮草充足" in frames and "[DONE]" in frames
    assert not connection.execute("SELECT * FROM council_proposal WHERE room_id=?", (room_id,))
    assert state_hash(room_manager._get_room(room_id)) == before

"""Advisor SSE must finish without parsing every unselected strategy via an LLM."""

import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from histrategy_engine.world import FactionState, Territory, WorldState

from histrategy.db import connection
from histrategy.llm.adapter import LLMAdapter
from histrategy.server.api import create_app

ADVICE = (
    "宜先固守，务农养民。\n\n"
    "【上策】备粮固守\n策令：在新野发展农业\n\n"
    "【下策】休养生息\n策令：固守新野，不主动进攻\n\n"
    "【玩家决策解析】先安民，再谋进取\n策令：新野发展农业\n策令：本季不征兵"
)


@pytest.mark.parametrize("goal", ["", "新野发展农业，不主动进攻"])
@pytest.mark.parametrize("provider_fails", [False, True])
def test_advisor_stream_has_no_intent_parse_fanout(tmp_path, monkeypatch, goal, provider_fails):
    monkeypatch.setattr(connection, "DATABASE_URL", f"sqlite:///{tmp_path / 'advisor.db'}")
    monkeypatch.setattr(connection, "_IS_SQLITE", True)
    monkeypatch.setattr(connection, "_SCHEMA_LOADED", False)
    connection.init_db()
    connection.execute_write("INSERT INTO game_room (id) VALUES (?)", ("advisor-test",))
    calls = []

    def provider(request):
        payload = json.loads(request.content)
        calls.append(payload)
        if provider_fails:
            return httpx.Response(503, text="provider unavailable")
        chunk = {"choices": [{"delta": {"content": ADVICE}}]}
        usage = {"choices": [], "usage": {"prompt_tokens": 30, "completion_tokens": 20, "total_tokens": 50}}
        return httpx.Response(200, text=f"data: {json.dumps(chunk)}\n\ndata: {json.dumps(usage)}\n\ndata: [DONE]\n\n")

    adapter = LLMAdapter(api_key="fake-key-no-network", api_base="https://provider.invalid", model="mock")
    adapter.client.close()
    adapter.client = httpx.Client(base_url="https://provider.invalid", transport=httpx.MockTransport(provider))
    monkeypatch.setattr("histrategy.llm.adapter.LLMAdapter", lambda: adapter)
    world = WorldState(
        factions={"shu": FactionState(id="shu", name="刘备", ruler_id="liubei", territories=["xinye"])},
        territories={"xinye": Territory(id="xinye", name="新野", owner_id="shu")},
    )
    room = SimpleNamespace(
        id="advisor-test",
        world_state=world,
        scenario="three-kingdoms",
        quarter_number=6,
        turn_summaries=[],
        metadata={"lang": "zh"},
    )
    monkeypatch.setattr("histrategy.server.room_manager._get_room", lambda _: room)

    try:
        with TestClient(create_app()) as client:
            with client.stream(
                "GET",
                "/api/rooms/advisor-test/advisor-stream",
                params={
                    "faction_id": "shu",
                    "lang": "zh",
                    "goal": goal,
                },
            ) as response:
                assert response.status_code == 200
                frames = [line.removeprefix("data: ") for line in response.iter_lines() if line.startswith("data: ")]
        assert frames[-1] == "[DONE]"
        assert len(calls) == 1 and calls[0]["stream"] is True
        decoded = [json.loads(frame) for frame in frames[:-1]]
        if not provider_fails:
            structured = next(
                frame for frame in decoded if isinstance(frame, dict) and frame.get("type") == "strategies"
            )
            assert len(structured["strategies"]) == 2
            assert len(structured["custom"]["commands"]) == 2
        assert not any(isinstance(frame, dict) and frame.get("type") == "parsed_commands" for frame in decoded)
        logs = connection.execute("SELECT call_type, faction_id, quarter_number, error FROM llm_call_log")
        assert len(logs) == 1
        assert logs[0]["call_type"] == "advisor"
        assert logs[0]["faction_id"] == "shu" and logs[0]["quarter_number"] == 7
        assert bool(logs[0]["error"]) is provider_fails
    finally:
        adapter.client.close()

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


def proposal_payload(goal):
    plans = [
        {"tier": "top", "title": "发展农业", "decision": "在新野发展农业",
         "commands": [{"type": "develop", "params": {"territory": "xinye", "focus": "agriculture"}}]},
        {"tier": "bottom", "title": "固守", "decision": "固守新野",
         "commands": [{"type": "defend", "params": {"territory": "xinye"}}]},
    ]
    if goal:
        plans.pop()
        plans.append({"tier": "custom", "title": "先安民", "decision": "新野发展农业，不募兵",
                      "commands": [{"type": "develop", "params": {"territory": "xinye"}}]})
    return {"analysis_markdown": "### 局势\n宜先**固守**，务农养民。", "plans": plans}



@pytest.mark.parametrize("goal", ["", "新野发展农业，不主动进攻"])
@pytest.mark.parametrize("provider_fails", [False, True])
@pytest.mark.parametrize("invalid", [False, True])
def test_advisor_stream_has_no_intent_parse_fanout(tmp_path, monkeypatch, goal, provider_fails, invalid):
    monkeypatch.setattr(connection, "DATABASE_URL", f"sqlite:///{tmp_path / 'advisor.db'}")
    monkeypatch.setattr(connection, "_IS_SQLITE", True)
    monkeypatch.setattr(connection, "_SCHEMA_LOADED", False)
    connection.init_db()
    connection.execute_write("INSERT INTO game_room (id) VALUES (?)", ("advisor-test",))
    calls = []
    raw_goal = f"  {goal}\n" if goal else ""

    def provider(request):
        assert connection.execute("SELECT goal, status FROM advisor_request") == [
            {"goal": raw_goal, "status": "started"}
        ]
        pending = connection.execute("SELECT status, call_type FROM llm_call_log")
        assert pending == [{"status": "started", "call_type": "advisor"}]
        payload = json.loads(request.content)
        calls.append(payload)
        assert payload["response_format"]["type"] == "json_schema"
        if provider_fails:
            return httpx.Response(503, text="provider unavailable")
        reply = proposal_payload(goal)
        if invalid:
            reply["plans"][0]["commands"][0]["params"]["territory"] = "phantom-city"
        content_frames = "".join(
            f"data: {json.dumps({'choices': [{'delta': {'content': character}}]})}\n\n"
            for character in json.dumps(reply, ensure_ascii=False)
        )
        usage = {"choices": [], "usage": {
            "prompt_tokens": 30, "completion_tokens": 20, "total_tokens": 50,
            "completion_tokens_details": {"reasoning_tokens": 5},
        }}
        return httpx.Response(200, text=content_frames + f"data: {json.dumps(usage)}\n\ndata: [DONE]\n\n")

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
                "POST",
                "/api/rooms/advisor-test/advisor-stream",
                json={
                    "faction_id": "shu",
                    "lang": "zh",
                    "goal": raw_goal,
                },
            ) as response:
                assert response.status_code == 200
                assert "no-transform" in response.headers["cache-control"]
                frames = [line.removeprefix("data: ") for line in response.iter_lines() if line.startswith("data: ")]
        assert frames[-1] == "[DONE]"
        assert len(calls) == 1 and calls[0]["stream"] is True
        decoded = [json.loads(frame) for frame in frames[:-1]]
        (request,) = connection.execute("SELECT * FROM advisor_request")
        assert (request["room_id"], request["faction_id"], request["quarter_number"]) == ("advisor-test", "shu", 7)
        assert (request["goal"], request["lang"], request["mode"]) == (raw_goal, "zh", "council")
        if not provider_fails and not invalid:
            text_chunks = [frame for frame in decoded if isinstance(frame, str)]
            assert "".join(text_chunks) == proposal_payload(goal)["analysis_markdown"]
            assert all(len(chunk) <= 50 for chunk in text_chunks)
            assert len(text_chunks) < 15
            structured = next(
                frame for frame in decoded if isinstance(frame, dict) and frame.get("type") == "strategies"
            )
            assert len(structured["strategies"]) == (1 if goal else 2)
            if goal:
                assert len(structured["custom"]["structured_commands"]) == 1
            else:
                assert structured["custom"] is None
            saved = connection.execute("SELECT * FROM council_proposal")
            assert len(saved) == 2
            assert request["status"] == "completed"
            assert request["analysis_markdown"] == "".join(text_chunks)
            plans = json.loads(request["plans"])
            assert [plan["tier"] for plan in plans] == ["top", "custom" if goal else "bottom"]
            for plan in plans:
                proposal = next(p for p in saved if p["id"] == plan["suggestion_id"])
                assert plan["title"] == proposal["title"]
                assert plan["decision"] == proposal["decision"]
                assert plan["commands"] == json.loads(proposal["commands"])
            assert structured["strategies"][0]["suggestion_id"] in {p["id"] for p in saved}
            assert json.loads(saved[0]["commands"])[0]["type"] in {"develop", "defend"}
        if provider_fails or invalid:
            assert not connection.execute("SELECT * FROM council_proposal")
            assert any(isinstance(frame, dict) and "error" in frame for frame in decoded)
            assert request["status"] == "failed"
            assert request["plans"] is None
        assert not any(isinstance(frame, dict) and frame.get("type") == "parsed_commands" for frame in decoded)
        logs = connection.execute(
            "SELECT call_type, faction_id, quarter_number, error, status, reasoning_tokens FROM llm_call_log"
        )
        assert len(logs) == 1
        assert logs[0]["call_type"] == "advisor"
        assert logs[0]["faction_id"] == "shu" and logs[0]["quarter_number"] == 7
        assert bool(logs[0]["error"]) is provider_fails
        assert logs[0]["status"] == ("error" if provider_fails else "completed")
        assert logs[0]["reasoning_tokens"] == (0 if provider_fails else 5)
    finally:
        adapter.client.close()

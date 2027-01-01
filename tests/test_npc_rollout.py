"""Multi-quarter forecasts must be reproducible, private and execute only the first order set."""

import json
import random
from copy import deepcopy
from types import SimpleNamespace

import pytest
from histrategy_engine.world import WorldStateSnapshot

from histrategy.engine.npc_rollout import RESPONSES, WEATHERS, build_strategy_planner
from histrategy.engine.scenario_loader import ScenarioLoader
from histrategy.llm.npc_decision_engine import NPCDecisionEngine


@pytest.fixture
def opening(monkeypatch):
    monkeypatch.setenv("HISTRATEGY_ENGINE", "v2")
    monkeypatch.setenv("HISTRATEGY_NPC_FORECAST_HORIZON", "2")
    return ScenarioLoader("three-kingdoms").build_world_state("shu")


def test_cao_can_preview_concentration_then_attack_and_only_send_first_quarter(opening):
    planner = build_strategy_planner(opening, "cao")
    march = next(c for c in planner.eligible if c.title == "Concentrate mobile troops on the frontier")
    followup = march.rollout["followups"][0]
    assert followup["quarter_offset"] == 1
    assert followup["orders"][0]["type"] == "attack"
    assert followup["orders"][0]["params"]["source_territory"] == march.commands[0]["params"]["destination"]
    cases = march.rollout["scenarios"]
    assert set(cases) == {f"{r}/{w}" for r in RESPONSES for w in WEATHERS}
    assert all(len(quarters) == 2 for quarters in cases.values())
    assert "xinye" in cases["hold/normal"][1]["cities_gained"]

    calls = []

    class Model:
        is_available = True

        def chat_structured(self, messages, **kwargs):
            calls.append(messages)
            marker = "Multi-quarter V2 forecast (conditional estimates computed by the engine):\n"
            data = json.loads(messages[1]["content"].split(marker)[1])
            assert data["horizon_quarters"] == data["schema_version"] == 2
            assert data["beam_width"] == 3
            row = next(c for c in data["candidates"] if c["id"] == march.id)
            scenarios = row["rollout"]["scenarios"]
            reference = next(group["quarters"] for group in scenarios if "hold/normal" in group["cases"])
            assert len(reference[0]) == len(data["trajectory_columns"])
            assert {case for group in scenarios for case in group["cases"]} == set(cases)
            assert "own_strategy_intent" in messages[1]["content"]
            return {"candidate_id": march.id, "decision": "先向宛城集结"}

    engine = NPCDecisionEngine(Model())
    decision, commands = engine.generate(
        opening,
        "cao",
        [
            {
                "turn": 1,
                "npc_decisions": {"cao": "上季集结"},
                "npc_orders": {"cao": []},
                "npc_command_outcomes": {"cao": [{"reason": "insufficient_troops"}]},
            }
        ],
    )
    assert commands == march.commands
    assert all(o["type"] == "move" for o in commands)
    assert "待实际结算后复核" in decision
    assert len(calls) == 1


def test_rollout_is_pure_and_opponent_response_uses_only_estimated_state(opening):
    opening.factions["cao"].treasury = 983456789
    before = WorldStateSnapshot.from_world_state(opening).to_dict()
    rng = random.getstate()
    first = build_strategy_planner(opening, "shu")
    other = deepcopy(opening)
    other.factions["cao"].treasury *= 3
    other.factions["cao"].food += 987654321
    other.factions["cao"].strength_actual += 70000
    second = build_strategy_planner(other, "shu")
    assert first.prompt() == second.prompt()
    assert WorldStateSnapshot.from_world_state(opening).to_dict() == before
    assert random.getstate() == rng
    assert "983456789" not in first.prompt() and "987654321" not in second.prompt()
    assert first.rival == "cao"
    assert first._opponent_orders(first.initial, "mobilize")
    assert first._opponent_orders(first.initial, "develop")[0]["type"] == "develop"
    # Hypothetical economic responses really execute in the projected world.
    held, _ = first._advance(first.initial, [], "hold", "normal", 0)
    developed, _ = first._advance(first.initial, [], "develop", "normal", 0)
    assert developed.factions["cao"].treasury != held.factions["cao"].treasury


@pytest.mark.parametrize("horizon", [1, 2])
def test_compact_npc_prompt_keeps_eligible_ids_and_worst_case_risk(opening, monkeypatch, horizon):
    monkeypatch.setenv("HISTRATEGY_NPC_PROMPT_FORMAT", "compact")
    planner = build_strategy_planner(opening, "cao", horizon=horizon)
    eligible = [candidate.id for candidate in planner.eligible]

    class Model:
        is_available = True
        thinking = "enabled"

        def chat_structured(self, messages, **kwargs):
            prompt = messages[1]["content"]
            assert len(prompt) < len(planner.prompt()) + len(prompt.split("-quarter conditional forecasts")[0])
            assert kwargs["response_format"]["json_schema"]["schema"]["properties"]["candidate_id"]["enum"] == eligible
            assert kwargs["max_tokens"] == 3072
            for candidate in planner.eligible:
                candidate_text = prompt.split(f"- {candidate.id} | ", 1)[1].split("\n- ", 1)[0]
                if candidate.rollout:
                    quarters = [row for path in candidate.rollout["scenarios"].values() for row in path]
                else:
                    quarters = list(candidate.forecasts.values())
                assert f"worst unmet food={max(row['food_unmet'] for row in quarters)}." in candidate_text
            return {"candidate_id": "hold", "decision": "休整"}

    engine = NPCDecisionEngine(Model(), scenario=opening.scenario)
    _, commands = engine._generate_llm(opening, "cao", opening.factions["cao"], [], None, planner=planner)
    assert commands == planner.select("hold").commands


@pytest.mark.parametrize("horizon", [3, 4])
def test_supported_horizons_and_risk_ranges(opening, horizon):
    p = build_strategy_planner(opening, "shu", horizon=horizon)
    for c in p.eligible:
        assert len(c.rollout["followups"]) == horizon - 1
        assert all(len(q) == horizon for q in c.rollout["scenarios"].values())
        for field, bounds in c.rollout["terminal_range"].items():
            values = [q[-1][field] for q in c.rollout["scenarios"].values()]
            assert bounds == [min(values), max(values)]
        assert c.rollout["relative_utility"]["mean"] >= c.rollout["relative_utility"]["worst"]


def test_advisor_receives_multi_quarter_forecast(opening, monkeypatch):
    from histrategy.server import council

    room = SimpleNamespace(id="rollout-advisor", scenario=opening.scenario, quarter_number=0, world_state=opening)
    data = {
        "analysis_markdown": "休养生息",
        "plans": [
            {"tier": tier, "title": "休整", "decision": "休整", "commands": [{"type": "rest", "params": {}}]}
            for tier in ("top", "bottom")
        ],
    }
    captured = []

    def chat_stream(messages, **kwargs):
        captured.append(messages[1]["content"])
        return iter([json.dumps(data, ensure_ascii=False)])

    from contextlib import nullcontext

    monkeypatch.setattr(council, "transaction", nullcontext)
    monkeypatch.setattr(council, "execute_write", lambda *args: 1)
    advisor = SimpleNamespace(
        _language="zh",
        _system_prompt="Council",
        _build_context=lambda *args: "State",
        _llm=SimpleNamespace(chat_stream=chat_stream),
    )
    events = list(council.generate_proposals(advisor, room, "shu", {}, {}, "Advice", ""))
    assert events[-1]["type"] == "strategies"
    assert "Multi-quarter V2 forecast" in captured[0]
    assert "trajectory_columns" in captured[0]
    assert len(captured) == 1


def test_mobilization_stress_can_include_allied_relief(opening):
    planner = build_strategy_planner(opening, "cao")
    orders = [{"type": "attack", "params": {"target_territory": "jiangxia"}}]
    relief = planner._allied_reinforcement(planner.initial, orders)
    assert relief and relief[0]["faction_id"] == "wu"
    assert relief[0]["params"]["destination"] == "jiangxia"
    assert relief[0]["params"]["source_territory"] in opening.territories["jiangxia"].neighbors
    assert not planner._allied_reinforcement(planner.initial, [])

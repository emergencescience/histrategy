"""Scenario prompt language and model action contracts must not drift."""

import re
from pathlib import Path

import pytest
from jsonschema import ValidationError, validate

from histrategy.llm.npc_decision_engine import _npc_response_format
from histrategy.parser.intent import _intent_orders_schema
from histrategy.parser.territory_catalog import load_territory_catalog

ROOT = Path(__file__).resolve().parents[1] / "scenarios"


@pytest.mark.parametrize("path", sorted(ROOT.glob("*/prompts/*_en.md")), ids=lambda p: str(p.relative_to(ROOT)))
def test_english_system_prompts_contain_no_chinese(path):
    assert not re.search(r"[\u3400-\u9fff]", path.read_text())


def test_three_kingdoms_npc_has_no_southern_ming_rules():
    prompt = (ROOT / "three-kingdoms/prompts/npc_decision.md").read_text()
    for foreign in ("山河鼎革", "南明", "大清", "nongminjun"):
        assert foreign not in prompt
    assert "可用命令类型" not in prompt


def test_npc_schema_shares_advisor_actions_and_parameter_constraints():
    schema = _npc_response_format("three-kingdoms")["json_schema"]["schema"]
    canonical = _intent_orders_schema(load_territory_catalog("three-kingdoms"))
    npc = schema["properties"]["commands"]["items"]["anyOf"]
    advisor = canonical["properties"]["commands"]["items"]["anyOf"]
    assert [b["properties"]["type"] for b in npc[:-2]] == [b["properties"]["type"] for b in advisor]
    assert [b["properties"]["type"]["enum"][0] for b in npc[-2:]] == ["conscript", "disband"]
    for invalid in (
        {"type": "attack", "params": {"target_territory": "Atlantis"}},
        {"type": "move", "params": {}},
        {"type": "invented_action", "params": {}},
    ):
        with pytest.raises(ValidationError):
            validate({"decision": "test", "commands": [invalid]}, schema)


def test_npc_schema_aliases_are_canonicalized_before_submission():
    from histrategy.engine.scenario_loader import ScenarioLoader
    from histrategy.llm.npc_decision_engine import NPCDecisionEngine

    class Model:
        is_available = True

        def chat_structured(self, messages, **kwargs):
            return {
                "decision": "攻宛城",
                "commands": [
                    {
                        "type": "attack",
                        "params": {
                            "source_territory": "新野",
                            "target_territory": "宛城",
                            "amount": 1000,
                        },
                    }
                ],
            }

    world = ScenarioLoader("three-kingdoms").build_world_state("shu")
    _, commands = NPCDecisionEngine(Model()).generate(world, "shu")
    assert commands[0]["params"]["source_territory"] == "xinye"
    assert commands[0]["params"]["target_territory"] == "wancheng"


def test_shared_military_packet_contains_own_local_units_not_enemy_private_resources():
    import json

    from histrategy.engine.scenario_loader import ScenarioLoader
    from histrategy.engine.strategy_context import military_decision_context

    world = ScenarioLoader("three-kingdoms").build_world_state("shu")
    world.factions["cao"].treasury = 112233445566
    raw = military_decision_context(world, "shu")
    packet = json.loads(raw.split("\n", 2)[2])
    expected = sum(a.total_troops for a in world.armies.values() if a.faction_id == "shu")
    assert sum(sum(units.values()) for units in packet["own_units_by_source"].values()) == expected
    assert "112233445566" not in raw
    assert "forecast" in raw
    assert all(p["owner"] not in world.factions["shu"].allies for p in packet["adjacent_non_allied_targets"])

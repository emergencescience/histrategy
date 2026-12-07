"""Initial NPC orders use real scenario IDs and language-independent enums."""

import json
from pathlib import Path

import pytest

from histrategy.engine.scenario_loader import ScenarioLoader
from histrategy.llm.npc_decision_engine import NPC_COMMAND_TYPES

SCENARIOS = Path(__file__).resolve().parents[1] / "scenarios"


@pytest.mark.parametrize("scenario", ["three-kingdoms", "rome-triumvirate", "nanming"])
def test_q0_commands_are_nonempty_and_match_initial_world(scenario):
    decisions = json.loads((SCENARIOS / scenario / "npc_decisions_q0.json").read_text())["decisions"]
    world = ScenarioLoader(scenario).build_world_state(next(iter(decisions)))
    for actor, translations in decisions.items():
        assert actor in world.factions
        assert translations["zh"]["commands"]
        assert translations["en"]["commands"]
        assert [(c["type"], c["params"]) for c in translations["zh"]["commands"]] == [
            (c["type"], c["params"]) for c in translations["en"]["commands"]
        ]
        for language, entry in translations.items():
            for command in entry["commands"]:
                assert command["type"] in NPC_COMMAND_TYPES, (actor, language, command)
                params = command["params"]
                for key in ("territory", "target_territory", "destination"):
                    if key in params:
                        assert params[key] in world.territories
                if command["type"] in {"defend", "develop", "recruit", "conscript"}:
                    assert world.territories[params["territory"]].owner_id == actor
                if "target_faction" in params:
                    assert params["target_faction"] in world.factions
                if "unit_type" in params:
                    assert params["unit_type"] in {"infantry", "cavalry", "archer", "navy"}

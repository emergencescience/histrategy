from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from histrategy_engine.military.battle_orders import compile_battle_orders
from histrategy_engine.world import Command

from histrategy.db.models import _serialize_world_state, deserialize_world_state
from histrategy.engine.quarterly_resolver import QuarterlyResolver
from histrategy.engine.scenario_loader import ScenarioLoader
from histrategy.engine.services import EngineServices
from histrategy.engine.state_applier import StateApplier
from histrategy.parser.intent import IntentParser
from histrategy.policy.policy_types import PolicyCommand
from histrategy.server.api import create_app


def test_reclamation_is_paid_once_and_completes_after_reload():
    world = ScenarioLoader("three-kingdoms").build_world_state("shu")
    services = EngineServices(scenario=world.scenario)
    territory = world.territories["xinye"]
    initial_hectares = territory.cultivated_hectares
    commands = IntentParser(None, scenario=world.scenario).parse("在新野开垦", "shu", ws=world)
    assert len(commands) == 1
    assert commands[0].params == {"territory": "xinye", "focus": "reclamation"}

    # Exercise the room's policy-parser fallback as well as the submitted intent.
    policy_command = PolicyCommand(type="develop", params=commands[0].params)
    resolver = QuarterlyResolver(turn_controller=services.turn_controller)
    first = resolver._execute_baseline(world, {"shu": [policy_command, *commands]}, SimpleNamespace(id="test"))

    outcomes = first.command_outcomes
    assert [outcome["status"] for outcome in outcomes] == ["applied", "rejected"]
    assert outcomes[-1]["reason"] == "reclamation_in_progress"
    assert outcomes[0]["treasury_delta"] < 0
    assert outcomes[0]["food_delta"] < 0
    pending = territory.pending_reclamation_hectares
    assert 0 < pending <= territory.cultivable_hectares - initial_hectares
    assert territory.cultivated_hectares == initial_hectares

    restored = deserialize_world_state(_serialize_world_state(world))
    restored_territory = restored.territories["xinye"]
    assert restored_territory.pending_reclamation_hectares == pending
    ledger = first.resource_changes["shu"]
    assert ledger["treasury_spent"] == ledger["recurring_treasury_paid"] - outcomes[0]["treasury_delta"]
    assert restored.factions["shu"].last_quarter_treasury_spent == ledger["treasury_spent"]
    services.turn_controller.execute_turn(restored, [], restored.year, restored.turn_number)
    assert restored_territory.cultivated_hectares == initial_hectares + pending
    assert restored_territory.pending_reclamation_hectares == 0


def test_atlas_uses_opening_data():
    response = TestClient(create_app()).get("/api/scenarios/three-kingdoms/atlas")
    assert response.status_code == 200
    snapshot = response.json()
    assert (snapshot["year"], snapshot["season"]) == (208, "spring")
    assert len(snapshot["territories"]) == 43
    xinye = next(t for t in snapshot["territories"] if t["id"] == "xinye")
    assert xinye["population"] == 30_000
    assert 0 < xinye["cultivated_hectares"] < xinye["cultivable_hectares"]


def test_opening_reserves_cover_a_normal_first_year():
    from histrategy_engine.economy import QuarterlyEngine

    world = ScenarioLoader("three-kingdoms").build_world_state("shu")
    services = EngineServices(scenario=world.scenario)
    economy = QuarterlyEngine(scenario=world.scenario)
    opening = {
        fid: (world.factions[fid].food, world.factions[fid].treasury)
        for fid in world.settled_faction_ids
    }

    for quarter in range(4):
        prior_treasury = {fid: world.factions[fid].treasury for fid in world.settled_faction_ids}
        result = services.turn_controller.execute_turn(world, [], world.year, world.turn_number)
        economy.execute_treasury_penalties(world, result, apply_to_player=True)
        for fid, (food, treasury) in opening.items():
            faction = world.factions[fid]
            changes = result.resource_changes[fid]
            assert changes["food_unmet"] == 0
            assert faction.food > 0
            assert changes["military_upkeep_due"] > 0
            assert changes["administration_due"] > 0
            assert not changes["recurring_treasury_unpaid"]
            assert faction.treasury == prior_treasury[fid] + changes["tax_revenue"] - changes["treasury_spent"]
            if quarter == 0:
                assert abs(faction.food - food) <= food / 4
                assert abs(faction.treasury - treasury) <= treasury / 4

    for fid, (_, treasury) in opening.items():
        assert abs(world.factions[fid].treasury - treasury) <= treasury * 0.15


@pytest.mark.parametrize(
    ("committed", "winner", "attacker_losses", "defender_losses", "macro_reason"),
    (
        (2000, "shu", 1000, 249, "attack_already_settled"),
        (7500, "cao", 749, 1500, "attack_already_settled"),
        (7501, "shu", 0, 0, "attack_did_not_arrive"),
    ),
)
def test_wancheng_attack_settles_the_committed_force_once(
    committed, winner, attacker_losses, defender_losses, macro_reason
):
    world = ScenarioLoader("three-kingdoms").build_world_state("cao")
    from histrategy_engine.world import UnitType

    attacker = next(a for a in world.armies.values() if a.faction_id == "cao" and a.location == "wancheng")
    defender = next(a for a in world.armies.values() if a.faction_id == "shu" and a.location == "xinye")
    attacker.units = {UnitType.INFANTRY: 3375, UnitType.CAVALRY: 2625, UnitType.ARCHER: 1500}
    defender.units = {UnitType.INFANTRY: 2750, UnitType.ARCHER: 1250, UnitType.CAVALRY: 1000}
    for fid in ("cao", "shu"):
        world.factions[fid].strength_actual = sum(a.total_troops for a in world.armies.values() if a.faction_id == fid)
    services = EngineServices(scenario=world.scenario)
    command = Command(
        "attack",
        {"source_territory": "wancheng", "target_territory": "xinye", "amount": committed},
        "cao",
    )
    orders = compile_battle_orders(world, {"cao": [command]}, "opening:1")
    result = services.turn_controller.execute_turn(world, [command], world.year, world.turn_number)

    assert world.territories["xinye"].owner_id == winner
    assert sum(sum(b.attacker_casualties.values()) for b in result.battles) == attacker_losses
    assert sum(sum(b.defender_casualties.values()) for b in result.battles) == defender_losses
    if not attacker_losses:
        assert result.command_outcomes[0]["reason"] == "insufficient_troops"

    proposal = {"attacker": "cao", "defender": "shu", "location": "xinye", "casualties": {}}
    summary = StateApplier.apply_macro_delta({"battle_results": [proposal]}, world, result, battle_orders=orders)
    assert summary["battles_settled"] == summary["troops_lost"] == 0
    assert proposal["settled"]["reason"] == macro_reason
    assert world.territories["xinye"].owner_id == winner

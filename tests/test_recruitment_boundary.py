"""Every actor must use the same recruitment phase and quotation."""

from copy import deepcopy
from types import SimpleNamespace

import pytest
from histrategy_engine.world import Command, UnitType

from histrategy.engine.quarterly_resolver import QuarterlyResolver
from histrategy.engine.scenario_loader import ScenarioLoader
from histrategy.engine.services import EngineServices


@pytest.fixture(autouse=True)
def isolated_database(tmp_path, monkeypatch):
    from histrategy.db import connection

    monkeypatch.setattr(connection, "DATABASE_URL", f"sqlite:///{tmp_path / 'recruitment.db'}")
    monkeypatch.setattr(connection, "_IS_SQLITE", True)
    monkeypatch.setattr(connection, "_SCHEMA_LOADED", False)
    connection.init_db()


def test_baseline_keeps_every_actors_orders_and_does_not_mutate_commands():
    seen = {}

    def execute(ws, commands, **kwargs):
        seen.update(commands)
        return "baseline"

    resolver = QuarterlyResolver(turn_controller=SimpleNamespace(execute_multi_faction_turn=execute))
    actions = [{"type": "recruit", "params": {"amount": 100}}, {"type": "attack", "params": {}}]
    ws = SimpleNamespace(player_faction_id="cao", year=208, turn=1)
    assert resolver._execute_baseline(ws, {"cao": actions, "shu": actions}, SimpleNamespace()) == "baseline"
    assert seen["cao"] == seen["shu"] == actions
    assert len(actions) == 2


@pytest.mark.parametrize("kind", ["recruit", "conscript", "disband"])
@pytest.mark.parametrize("unit", ["infantry", "navy"])
def test_same_order_has_same_cost_food_and_troops_for_player_and_npc(kind, unit):
    world = ScenarioLoader("three-kingdoms").build_world_state("wu")
    world.factions["wu"].food = 100000
    world.factions["wu"].treasury = 100000
    world.factions["wu"].strength_actual = 10000
    # Leave headroom for explicit conscription and make deployment consistent.
    for army in world.armies.values():
        if army.faction_id == "wu":
            army.units = {}
    army = next(a for a in world.armies.values() if a.faction_id == "wu")
    army.units = {UnitType.INFANTRY: 10000}
    npc_world = deepcopy(world)
    npc_world.player_faction_id = "shu"
    command = Command(type=kind, faction_id="wu", params={"territory": "jianye", "unit_type": unit, "amount": 100})
    records = []
    for ws in (world, npc_world):
        controller = EngineServices(None).turn_controller
        baseline = QuarterlyResolver(turn_controller=controller)._execute_baseline(
            ws, {"wu": [command]}, SimpleNamespace(id="recruitment-test")
        )
        outcomes = [c for c in baseline.command_outcomes if c.get("action") == kind]
        assert len(outcomes) == 1
        assert outcomes[0]["status"] == "applied", outcomes
        records.append((deepcopy(ws.factions["wu"]), outcomes))
    assert records[0] == records[1]
    if kind == "recruit":
        price = 8 if unit == "navy" else 3
        assert records[0][1][0]["treasury_delta"] == -price * 100


def test_full_resolver_recruits_each_actor_once_with_exact_stock_changes(monkeypatch):
    from histrategy.engine.decision_bus import DecisionResult

    monkeypatch.setenv("HISTRATEGY_ENGINE", "v2")
    world = ScenarioLoader("three-kingdoms").build_world_state("wu")
    for faction in world.factions.values():
        faction.food = faction.treasury = 1000000
    before = deepcopy(world)
    decisions = {
        fid: DecisionResult(fid, source="llm", commands=[{
            "type": "recruit", "params": {"territory": city, "unit_type": unit, "amount": 100},
        }])
        for fid, city, unit in (("wu", "jianye", "navy"), ("cao", "xuchang", "infantry"))
    }
    room = SimpleNamespace(
        id="recruit-once", scenario="three-kingdoms", quarter_number=0, active_slots=lambda: [], turn_summaries=[]
    )
    result = QuarterlyResolver(turn_controller=EngineServices(None).turn_controller).resolve(room, world, decisions)
    for fid, price, food_price in (("wu", 8, 2), ("cao", 3, 1)):
        outcomes = [c for c in result.baseline.command_outcomes if c.get("faction") == fid
                    and c.get("action") == "recruit"]
        assert len(outcomes) == 1 and outcomes[0]["status"] == "applied"
        accepted = outcomes[0]["amount"]
        changes = result.baseline.resource_changes[fid]
        assert world.factions[fid].strength_actual == before.factions[fid].strength_actual + accepted
        recurring = changes["recurring_treasury_paid"]
        assert changes["treasury_spent"] == recurring + price * accepted
        assert world.factions[fid].treasury == (
            before.factions[fid].treasury + changes["tax_revenue"] - recurring - price * accepted
        )
        assert world.factions[fid].food == before.factions[fid].food + changes["food_delta"] - food_price * accepted


def test_repeated_levies_share_one_turn_budget():
    world = ScenarioLoader("three-kingdoms").build_world_state("wu")
    world.factions["wu"].strength_actual = 0
    for army in world.armies.values():
        if army.faction_id == "wu":
            army.units = {}
    world.factions["wu"].food = world.factions["wu"].treasury = 1000000
    orders = [Command(type="conscript", faction_id="wu", params={"amount": 100000})] * 3
    result = QuarterlyResolver(turn_controller=EngineServices(None).turn_controller)._execute_baseline(
        world, {"wu": orders}, SimpleNamespace(id="levy-budget")
    )
    accepted = [c for c in result.command_outcomes if c.get("action") == "conscript" and c["status"] == "applied"]
    assert len(accepted) == 1
    assert accepted[0]["amount"] <= world.factions["wu"].population * 0.02

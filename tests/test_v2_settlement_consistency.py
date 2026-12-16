"""Regressions for audited alliance, ration and economic settlement failures."""

from copy import deepcopy
from types import SimpleNamespace

import pytest
from histrategy_engine.domestic import ClimateEvent
from histrategy_engine.world import Army, Command, FactionState, Season, Territory, UnitType, WorldState

from histrategy.db.models import _serialize_world_state, deserialize_world_state
from histrategy.engine.quarterly_resolver import QuarterlyResolver
from histrategy.engine.scenario_loader import ScenarioLoader
from histrategy.engine.services import EngineServices


def winter_world(cities=1):
    territories = {
        f"city{i}": Territory(
            id=f"city{i}", name=f"City {i}", owner_id="wu", population=60000 // cities, development=50
        )
        for i in range(cities)
    }
    return WorldState(
        year=208, season=Season.WINTER, scenario="three-kingdoms", player_faction_id="wu",
        territories=territories,
        factions={"wu": FactionState(
            id="wu", name="Wu", ruler_id="ruler", territories=list(territories),
            population=60000, strength_actual=10000, food=100000, treasury=100000, morale_actual=60,
        )},
        armies={f"army{i}": Army(
            id=f"army{i}", faction_id="wu", location=f"city{i}", units={UnitType.INFANTRY: 10000 // cities}
        ) for i in range(cities)},
    )


@pytest.fixture(autouse=True)
def isolated_database(tmp_path, monkeypatch):
    from histrategy.db import connection

    monkeypatch.setattr(connection, "DATABASE_URL", f"sqlite:///{tmp_path / 'settlement.db'}")
    monkeypatch.setattr(connection, "_IS_SQLITE", True)
    monkeypatch.setattr(connection, "_SCHEMA_LOADED", False)
    connection.init_db()


def settle(world):
    room = SimpleNamespace(
        id="isolated-settlement", scenario="three-kingdoms", quarter_number=world.turn_number,
        active_slots=lambda: [], turn_summaries=[],
    )
    result = QuarterlyResolver(turn_controller=EngineServices(None).turn_controller).resolve(room, world, {})
    return result


@pytest.mark.parametrize("opening_food", [10000, 1000000])
def test_winter_uses_stored_grain_for_population_and_unrest(opening_food):
    world = winter_world()
    world.factions["wu"].food = opening_food
    result = settle(world)
    assert world.territories["city0"].population >= 60000
    changes = result.baseline.resource_changes["wu"]
    assert changes["food_unmet"] == 0
    assert not changes["famine_occurred"]
    assert world.factions["wu"].strength_actual == 10000
    assert world.factions["wu"].food == opening_food + changes["food_delta"]
    # Tax can still cause unrest; full rations contribute no shortage unrest.
    assert world.territories["city0"].unrest == 3


def test_exactly_enough_rations_is_not_starvation():
    world = winter_world()
    domestic = EngineServices(None).domestic_engine
    city = world.territories["city0"]
    harvest = domestic.calculate_food_production(city, Season.WINTER, ClimateEvent.NORMAL)
    need = domestic.calculate_food_consumption(city, 10000, Season.WINTER.supply_multiplier)
    world.factions["wu"].food = need - harvest
    result = settle(world)
    assert world.factions["wu"].food == 0
    assert result.baseline.resource_changes["wu"]["food_unmet"] == 0
    assert world.factions["wu"].strength_actual == 10000
    assert city.population >= 60000


def test_real_ration_shortfall_applies_one_proportional_attrition_phase():
    world = winter_world()
    world.factions["wu"].food = 0
    result = settle(world)
    changes = result.baseline.resource_changes["wu"]
    assert 0 < changes["food_unmet"] <= changes["food_demand"]
    fraction = changes["food_unmet"] / changes["food_demand"]
    expected = int(10000 * 0.03 * fraction)
    assert world.factions["wu"].strength_actual == 10000 - expected
    assert sum(a.total_troops for a in world.armies.values()) == 10000 - expected
    assert world.territories["city0"].population == 60000 + int(-60000 * 0.03 * fraction)
    assert world.factions["wu"].food == 0
    assert changes["famine_occurred"]
    penalties = result.macro_delta["settlement_receipt"]["narrative_evidence"]["penalties"]
    assert len(penalties) == 1
    assert penalties[0]["losses"] == [{"reason": "缺粮减员", "amount": expected}]


def test_population_can_share_grain_across_same_faction_cities():
    world = winter_world(2)
    world.factions["wu"].food = 100000
    world.territories["city0"].fertility = 1
    before = {tid: t.population for tid, t in world.territories.items()}
    settle(world)
    assert all(t.population >= before[tid] for tid, t in world.territories.items())


def test_faction_morale_does_not_depend_on_map_partition():
    worlds = [winter_world(1), winter_world(2)]
    for world in worlds:
        world.factions["wu"].tax_rate = 0.4
        settle(world)
    first, second = (w.factions["wu"] for w in worlds)
    assert first.morale_actual == second.morale_actual
    assert first.legitimacy == second.legitimacy


def test_morale_only_fiscal_penalty_is_visible_in_receipt():
    world = winter_world()
    world.factions["wu"].treasury = 100
    result = settle(world)
    penalties = result.macro_delta["settlement_receipt"]["narrative_evidence"]["penalties"]
    assert len(penalties) == 1
    assert not penalties[0]["losses"]
    assert penalties[0]["morale_delta"] < 0


@pytest.mark.parametrize("asymmetric", [False, True])
def test_allied_co_location_and_attack_do_not_fight_or_transfer_ownership(asymmetric):
    world = ScenarioLoader("three-kingdoms").build_world_state("wu")
    if asymmetric:
        world.factions["wu"].allies = []
    army = next(a for a in world.armies.values() if a.faction_id == "wu")
    army.location = "jiangxia"
    controller = EngineServices(None).turn_controller
    controller.map_engine.load_territories(world.territories)
    before = deepcopy(world)
    assert not controller._resolve_all_battles(world)
    assert world == before
    outcome = controller._execute_move(Command(
        type="attack", faction_id="wu",
        params={"source_territory": "jiangxia", "target_territory": "xinye", "amount": 100},
    ), world)
    assert not outcome["success"] and outcome["reason"] == "allied_target"
    assert world == before


def test_breaking_alliance_explicitly_allows_combat():
    world = ScenarioLoader("three-kingdoms").build_world_state("wu")
    army = next(a for a in world.armies.values() if a.faction_id == "wu")
    army.location = "jiangxia"
    for faction in world.factions.values():
        faction.food = 1000000
    result = EngineServices(None).turn_controller.execute_turn(world, [Command(
        type="negotiate", faction_id="wu", params={"target_faction": "shu", "action": "break_alliance"},
    )], year=208, turn_number=1)
    assert result.battles
    assert not EngineServices(None).turn_controller._are_allies(world, "wu", "shu")


def test_twenty_quarter_peaceful_campaign_preserves_allied_city_and_food_accounting(monkeypatch):
    monkeypatch.setenv("HISTRATEGY_ENGINE", "v2")
    world = ScenarioLoader("three-kingdoms").build_world_state("wu")
    for faction in world.factions.values():
        faction.food = faction.treasury = 1000000
    allied = next(a for a in world.armies.values() if a.faction_id == "wu")
    allied.location = "jiangxia"
    owners = {tid: t.owner_id for tid, t in world.territories.items()}
    for quarter in range(20):
        before = deepcopy(world)
        result = settle(world)
        assert not result.baseline.battles
        assert {tid: t.owner_id for tid, t in world.territories.items()} == owners
        for fid in world.settled_faction_ids:
            changes = result.baseline.resource_changes[fid]
            assert world.factions[fid].food == before.factions[fid].food + changes["food_delta"]
            assert changes["food_unmet"] == 0
            assert changes["food_consumed"] + changes["food_unmet"] == changes["food_demand"]
            assert changes["food_delta"] == (
                changes["food_produced"] + changes.get("off_territory_food", 0) - changes["food_consumed"]
            )
            assert changes["treasury_spent"] == changes["recurring_treasury_paid"]
            assert world.factions[fid].treasury == (
                before.factions[fid].treasury + changes["tax_revenue"] - changes["recurring_treasury_paid"]
            )
            assert all(t.population >= before.territories[tid].population
                       for tid, t in world.territories.items() if t.owner_id == fid)
        # Exercise persistence on every turn, rather than carrying hidden transient state.
        world = deserialize_world_state(_serialize_world_state(world))
    assert world.year == 213


def test_alliance_formed_this_turn_blocks_an_attack_in_same_turn():
    world = ScenarioLoader("three-kingdoms").build_world_state("wu")
    world.factions["wu"].allies = []
    world.factions["shu"].allies = []
    world.factions["wu"].relations["shu"] = 0
    world.factions["shu"].relations["wu"] = 0
    for faction in world.factions.values():
        faction.food = 1000000
    commands = [
        Command(type="negotiate", faction_id="wu", params={"target_faction": "shu", "action": "form_alliance"}),
        Command(type="attack", faction_id="wu", params={
            "source_territory": "chaisang", "target_territory": "jiangxia", "amount": 100,
        }),
    ]
    result = EngineServices(None).turn_controller.execute_turn(world, commands, year=208, turn_number=1)
    assert not result.battles
    attack = next(c for c in result.command_outcomes if c.get("action") == "attack")
    assert not attack["success"] and attack["reason"] == "allied_target"
    assert world.territories["jiangxia"].owner_id == "shu"


def test_frozen_factions_do_not_report_trial_income_as_applied():
    world = ScenarioLoader("three-kingdoms").build_world_state("wu")
    before = deepcopy(world.factions["liubiao"])
    result = settle(world)
    assert result.baseline.resource_changes["liubiao"] == {
        "economic_applied": False, "food_delta": 0, "tax_revenue": 0,
    }
    assert world.factions["liubiao"].food == before.food
    assert world.factions["liubiao"].treasury == before.treasury

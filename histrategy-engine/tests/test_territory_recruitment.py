"""Accepted troop amounts and quarter budgets must govern all stock changes."""

from copy import deepcopy

import pytest
from histrategy_engine.military import MilitaryEngine
from histrategy_engine.military.recruitment import TerritoryRecruitmentRules
from histrategy_engine.turn import TurnController
from histrategy_engine.world import Army, Command, FactionState, Territory, UnitType, WorldState


def recruitment_world():
    return WorldState(
        player_faction_id="cao",
        territories={"city": Territory(id="city", name="城", owner_id="cao", population=10000)},
        factions={
            "cao": FactionState(
                id="cao",
                name="曹操",
                ruler_id="cao",
                population=10000,
                strength_actual=1000,
                treasury=20000,
                territories=["city"],
            )
        },
        armies={
            "army": Army(
                id="army", faction_id="cao", location="city", units={UnitType.INFANTRY: 1000}
            )
        },
    )


def test_controller_uses_approved_not_requested_amount_and_one_budget():
    world = recruitment_world()
    controller = TurnController(None, None, None, MilitaryEngine(), None)
    command = Command(
        type="recruit", faction_id="cao", params={"territory": "city", "amount": 5000}
    )
    ledger = {}
    controller._execute_domestic(command, world, ledger)
    assert world.factions["cao"].strength_actual == 1500
    assert world.armies["army"].total_troops == 1500
    assert world.territories["city"].population == 9500
    assert world.factions["cao"].treasury == 18500
    assert ledger["cao"]["treasury_spent"] == 1500
    snapshot = deepcopy(world)
    controller._execute_domestic(command, world, ledger)
    assert world == snapshot and ledger["cao"]["treasury_spent"] == 1500


def test_domain_entry_is_actor_independent_and_resource_checked():
    world = recruitment_world()
    engine = MilitaryEngine()
    snapshot = deepcopy(world)
    result = engine.apply_territory_recruitment(
        world, "cao", "city", UnitType.CAVALRY, 100, budgets={}
    )
    assert not result.success and world == snapshot
    world.territories["city"].owner_id = "shu"
    snapshot = deepcopy(world)
    result = engine.apply_territory_recruitment(
        world, "cao", "city", UnitType.INFANTRY, 100, budgets={}
    )
    assert not result.success and world == snapshot


@pytest.mark.parametrize("amount", [True, 0, -1, float("nan"), 1.5, "100"])
def test_invalid_amount_has_no_side_effects(amount):
    world = recruitment_world()
    snapshot = deepcopy(world)
    result = MilitaryEngine().apply_territory_recruitment(
        world, "cao", "city", UnitType.INFANTRY, amount, budgets={}
    )
    assert not result.success and world == snapshot


def test_scenario_rate_changes_approved_amount():
    world = recruitment_world()
    engine = MilitaryEngine(
        territory_recruitment_rules=TerritoryRecruitmentRules.from_mapping({"max_rate": 0.01})
    )
    result = engine.apply_territory_recruitment(
        world, "cao", "city", UnitType.INFANTRY, 1000, budgets={}
    )
    assert result.amount == 100 and world.factions["cao"].strength_actual == 1100


def test_budget_can_reset_next_turn_but_not_mid_turn():
    world = recruitment_world()
    engine = MilitaryEngine()
    budget = {}
    assert (
        engine.apply_territory_recruitment(
            world, "cao", "city", UnitType.INFANTRY, 1000, budgets=budget
        ).amount
        == 500
    )
    assert not engine.apply_territory_recruitment(
        world, "cao", "city", UnitType.INFANTRY, 1000, budgets=budget
    ).success
    assert (
        engine.apply_territory_recruitment(
            world, "cao", "city", UnitType.INFANTRY, 1000, budgets={}
        ).amount
        == 475
    )

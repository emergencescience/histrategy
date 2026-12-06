"""Domain migration: scenario config, snapshot effects and penalty accounting."""

from copy import deepcopy
from types import SimpleNamespace

import pytest
import yaml
from histrategy_engine.economy import EconomyParams, QuarterlyEngine
from histrategy_engine.economy.penalties import PenaltyRules, plan_penalties
from histrategy_engine.rules.interpreter import RuleInterpreter
from histrategy_engine.world import Army, FactionState, Territory, UnitType


def economy_world():
    faction = FactionState(
        id="cao",
        name="曹操",
        ruler_id="cao",
        territories=["city"],
        population=10000,
        strength_actual=1000,
        treasury=20000,
        food=5000,
        morale_actual=50,
    )
    territory = Territory(id="city", name="城", owner_id="cao", population=10000, development=50)
    army = Army(id="army", faction_id="cao", location="city", units={UnitType.INFANTRY: 1000})
    return SimpleNamespace(
        factions={"cao": faction},
        territories={"city": territory},
        armies={"army": army},
        player_faction_id="cao",
    )


def penalty_rules():
    return PenaltyRules.from_mapping(RuleInterpreter().get_constant("treasury_penalties"))


def test_scenario_profiles_and_constructor_override():
    assert EconomyParams.for_scenario("rome-triumvirate").season_food_multipliers == (
        1.4,
        0.8,
        1.1,
        0.9,
    )
    assert EconomyParams.for_scenario("nanming").season_food_multipliers == (1.0, 1.2, 1.5, 0.3)
    assert EconomyParams(max_tax_rate=0.8).max_tax_rate == 0.8


def test_quarterly_tuning_is_loaded_from_scenario(tmp_path, monkeypatch):
    data = yaml.safe_load(
        (RuleInterpreter.scenario_root() / "three-kingdoms/rules/economy.yaml").read_text()
    )
    data["quarterly_economy"]["base_tax_revenue_per_pop"] = 0.03
    target = tmp_path / "three-kingdoms/rules"
    target.mkdir(parents=True)
    (target / "economy.yaml").write_text(yaml.safe_dump(data))
    monkeypatch.setenv("HISTRATEGY_SCENARIOS_DIR", str(tmp_path))
    world = economy_world()
    assert QuarterlyEngine().execute_quarter(world, [], 208, 0).tax_revenue["cao"] == 90


@pytest.mark.parametrize(
    "changes",
    [
        {"max_tax_rate": 2},
        {"conscript_cost": 0},
        {"base_food_per_soldier": float("nan")},
        {"season_food_multipliers": [1, 2]},
        {"unknown": 1},
        {"draft_population_bands": [[50000, 0.5], [40000, 0.1]]},
    ],
)
def test_invalid_parameters_rejected(changes):
    with pytest.raises(ValueError):
        EconomyParams(**changes)


def test_plan_does_not_mutate_and_commit_applies_reported_effects():
    world = economy_world()
    before = deepcopy(world)
    engine = QuarterlyEngine()
    command = SimpleNamespace(type="conscript", params={"amount": 100})
    plan = engine.plan_quarter(world, [command], 208, 0)
    assert world == before and engine._draft_streak == {}
    result = engine.commit_quarter(world, plan)
    assert world.factions["cao"].food == max(
        0, int(before.factions["cao"].food + result.food_delta["cao"])
    )
    assert (
        world.territories["city"].development
        == before.territories["city"].development + result.development_changes["cao"]["city"]
    )
    assert engine._draft_streak["cao"] == 1
    after = deepcopy(world)
    with pytest.raises(ValueError, match="Stale"):
        engine.commit_quarter(world, plan)
    assert world == after


def test_stale_world_does_not_commit_any_effect():
    world = economy_world()
    engine = QuarterlyEngine()
    plan = engine.plan_quarter(world, [], 208, 0)
    world.territories["city"].population += 1
    expected = deepcopy(world)
    with pytest.raises(ValueError, match="Stale"):
        engine.commit_quarter(world, plan)
    assert world == expected and engine._draft_streak == {}


def test_failed_calculation_does_not_mutate_world_or_draft_streak():
    world = economy_world()
    before = deepcopy(world)
    engine = QuarterlyEngine()
    command = SimpleNamespace(type="conscript", params={"amount": float("nan")})
    with pytest.raises(ValueError):
        engine.execute_quarter(world, [command], 208, 0)
    assert world == before and engine._draft_streak == {}


def test_law_tax_revenue_matches_actual_budget():
    world = economy_world()
    before = world.factions["cao"].treasury
    engine = QuarterlyEngine(EconomyParams(military_maintenance_per_soldier=0))
    result = engine.execute_quarter(
        world, [SimpleNamespace(type="law", params={"name": "盐铁专卖"})], 208, 0
    )
    assert world.factions["cao"].treasury - before == int(result.tax_revenue["cao"])


def test_penalties_compose_without_resurrection_or_rout_stacking():
    plan = plan_penalties(treasury=0, food=0, strength=100000, morale=4, rules=penalty_rules())
    assert plan.after_strength < 92000
    assert sum(amount for _, amount in plan.losses) == 100000 - plan.after_strength
    assert not any(label == "士气溃散" for label, _ in plan.losses)
    assert plan.after_morale == 0


def test_penalty_army_counts_match_total_and_population_does_not_grow():
    world = economy_world()
    f = world.factions["cao"]
    f.strength_actual = 100000
    f.treasury = 0
    f.food = 0
    world.armies["army"].units[UnitType.INFANTRY] = 100000
    pop = f.population
    engine = QuarterlyEngine()
    plan = engine.execute_treasury_penalties(world, apply_to_player=True)["cao"]
    assert world.armies["army"].total_troops == f.strength_actual == plan.after_strength
    assert f.population == pop


def test_all_penalty_inputs_validated_before_any_faction_changes():
    world = economy_world()
    world.factions["cao"].treasury = 0
    world.factions["bad"] = FactionState(
        id="bad", name="Bad", ruler_id="bad", treasury=float("nan")
    )
    before = world.factions["cao"].morale_actual
    with pytest.raises(ValueError):
        QuarterlyEngine().execute_treasury_penalties(world, apply_to_player=True)
    assert world.factions["cao"].morale_actual == before


def test_stale_army_units_are_reported_as_reconciliation_not_casualties():
    world = economy_world()
    world.armies["army"].units[UnitType.INFANTRY] = 2000
    plan = QuarterlyEngine().execute_treasury_penalties(world, apply_to_player=True)["cao"]
    assert plan.reconciled_units == 1000
    assert not plan.losses
    assert world.armies["army"].total_troops == 1000


def test_unsettled_scenery_is_not_economically_simulated_or_penalized():
    world = economy_world()
    world.settled_faction_ids = ["cao"]
    world.factions["scenery"] = FactionState(
        id="scenery", name="Scenery", ruler_id="scenery", treasury=0, food=0, strength_actual=10000
    )
    original = deepcopy(world.factions["scenery"])
    engine = QuarterlyEngine()
    engine.execute_quarter(world, [], 208, 0)
    engine.execute_treasury_penalties(world, apply_to_player=True)
    assert world.factions["scenery"] == original

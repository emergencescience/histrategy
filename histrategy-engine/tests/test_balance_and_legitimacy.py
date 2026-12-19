import random

import pytest

from histrategy_engine import (
    Army,
    Character,
    DomesticEngine,
    FactionState,
    MapEngine,
    MilitaryEngine,
    Season,
    Territory,
    TurnController,
    UnitType,
    WorldState,
)
from histrategy_engine.ai import DecisionEngine
from histrategy_engine.character import CharacterEngine


def test_food_consumption_calculation():
    # Test food consumption calculations with troops and population
    dom_eng = DomesticEngine()

    t1 = Territory(id="t1", name="新野", population=30000)

    assert dom_eng.calculate_food_consumption(t1, troops=0, supply_multiplier=1.0) == 300
    assert dom_eng.calculate_food_consumption(t1, troops=5000, supply_multiplier=1.0) == 550
    assert dom_eng.calculate_food_consumption(t1, troops=5000, supply_multiplier=1.5) == 675


@pytest.mark.parametrize("opening_food, famine", [(1000, False), (650, True)])
def test_turn_controller_famine_and_public_support(opening_food, famine):
    # Setup Engines
    map_eng = MapEngine()
    char_eng = CharacterEngine()
    dom_eng = DomesticEngine()
    mil_eng = MilitaryEngine()
    dec_eng = DecisionEngine()

    tc = TurnController(map_eng, char_eng, dom_eng, mil_eng, dec_eng)

    # Setup world state
    t1 = Territory(id="t1", name="新野", owner_id="shu", population=30000, development=25)
    map_eng.load_territories({"t1": t1})

    factions = {
        "shu": FactionState(
            id="shu",
            name="刘备军",
            ruler_id="liubei",
            capital="t1",
            territories=["t1"],
            strength_actual=5000,
            treasury=3000,
            food=opening_food,
            tax_rate=0.2,
            morale_actual=70,
            prestige=35,
        )
    }

    armies = {
        "army_shu_1": Army(
            id="army_shu_1", faction_id="shu", location="t1", units={UnitType.INFANTRY: 5000}
        )
    }

    world = WorldState(
        year=207,
        season=Season.WINTER,
        turn_number=1,
        scenario="three-kingdoms",
        player_faction_id="shu",
        territories={"t1": t1},
        characters={},
        factions=factions,
        armies=armies,
    )

    result = tc.execute_turn(world, player_commands=[], year=207, turn_number=1)

    faction = world.factions["shu"]
    changes = result.resource_changes["shu"]
    assert changes["food_delta"] == (-650 if famine else 18 - 675)
    assert faction.food == (0 if famine else 343)
    assert changes.get("famine_occurred", False) is famine
    assert changes["food_unmet"] == (7 if famine else 0)
    # Population uses actual rations; military penalties run later, exactly once.
    assert faction.morale_actual == 71
    assert world.territories["t1"].population == (29991 if famine else 30030)
    assert world.armies["army_shu_1"].total_troops == 5000

    from histrategy_engine.economy import QuarterlyEngine

    QuarterlyEngine().execute_treasury_penalties(world, result, apply_to_player=True)
    expected_troops = 4998 if famine else 5000
    assert faction.strength_actual == expected_troops
    assert world.armies["army_shu_1"].total_troops == expected_troops


def test_turn_controller_heavy_tax_public_support():
    # Setup Engines
    map_eng = MapEngine()
    char_eng = CharacterEngine()
    dom_eng = DomesticEngine()
    mil_eng = MilitaryEngine()
    dec_eng = DecisionEngine()
    tc = TurnController(map_eng, char_eng, dom_eng, mil_eng, dec_eng)

    t1 = Territory(id="t1", name="新野", owner_id="shu", population=30000, development=25)
    map_eng.load_territories({"t1": t1})

    factions = {
        "shu": FactionState(
            id="shu",
            name="刘备军",
            ruler_id="liubei",
            capital="t1",
            territories=["t1"],
            strength_actual=5000,
            treasury=3000,
            food=100000,  # Plenty of food, no famine
            tax_rate=0.45,  # Heavy tax! (rate >= 0.4)
            morale_actual=70,
            prestige=35,
        )
    }

    world = WorldState(
        year=207,
        season=Season.SPRING,
        turn_number=1,
        scenario="207",
        player_faction_id="shu",
        territories={"t1": t1},
        characters={},
        factions=factions,
        armies={},
    )

    tc.execute_turn(world, player_commands=[], year=207, turn_number=1)

    # Tax pressure is applied through the existing domestic support effect.
    assert world.factions["shu"].morale_actual < 70


def test_winter_loyalty_and_defection():
    # Setup Engines
    map_eng = MapEngine()
    char_eng = CharacterEngine()
    dom_eng = DomesticEngine()
    mil_eng = MilitaryEngine()
    dec_eng = DecisionEngine()
    tc = TurnController(map_eng, char_eng, dom_eng, mil_eng, dec_eng)

    t1 = Territory(id="t1", name="新野", owner_id="shu", population=30000, development=25)
    map_eng.load_territories({"t1": t1})

    factions = {
        "shu": FactionState(
            id="shu",
            name="刘备军",
            ruler_id="liubei",
            capital="t1",
            territories=["t1"],
            strength_actual=5000,
            treasury=3000,
            food=100000,
            tax_rate=0.2,
            morale_actual=10,  # Very low public support!
            prestige=35,
        )
    }

    characters = {
        "liubei": Character(
            id="liubei",
            name="刘备",
            faction_id="shu",
            location="t1",
            alive=True,
            birth=161,
            death=223,
        ),
        # Officer with high politics and low loyalty
        "mihe": Character(
            id="mihe",
            name="糜芳",
            faction_id="shu",
            location="t1",
            alive=True,
            politics=85,
            loyalty=18,
            birth=165,
            death=220,
        ),
    }
    char_eng.load_characters(characters)

    armies = {
        "army_shu_1": Army(
            id="army_shu_1",
            faction_id="shu",
            location="t1",
            commander_id="mihe",
            units={UnitType.INFANTRY: 1000},
        )
    }

    world = WorldState(
        year=207,
        season=Season.WINTER,
        turn_number=1,  # WINTER season triggers annual loyalty change
        scenario="207",
        player_faction_id="shu",
        territories={"t1": t1},
        characters=characters,
        factions=factions,
        armies=armies,
    )

    # We want to force a defection in character engine check
    # Let's seed random or monkeypatch random.random to return 0.0 to ensure defection is triggered
    orig_random = random.random
    random.random = lambda: 0.0

    try:
        result = tc.execute_turn(world, player_commands=[], year=207, turn_number=1)
    finally:
        random.random = orig_random

    # mihe loyalty: starts at 18
    # Low public support and high political skill cause loyalty to decline.
    # Since loyalty is 12 < 20 and random.random returned 0.0, defection is triggered!
    assert characters["mihe"].loyalty < 18
    assert characters["mihe"].faction_id == ""
    assert characters["mihe"].is_commanding is False
    # Army commander should be cleared
    assert armies["army_shu_1"].commander_id == ""

    # Defection event should be recorded in turn result
    defections = [e for e in result.character_events if e.get("type") == "defection"]
    assert len(defections) > 0
    assert defections[0]["character_id"] == "mihe"

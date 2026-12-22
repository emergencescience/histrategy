from copy import deepcopy

from fastapi.testclient import TestClient
from histrategy_engine.world import Command, UnitType

from histrategy.db.models import _serialize_world_state, deserialize_world_state
from histrategy.engine.scenario_loader import ScenarioLoader
from histrategy.engine.services import EngineServices
from histrategy.parser.intent import IntentParser
from histrategy.parser.territory_catalog import load_territory_catalog
from histrategy.server.api import create_app


def test_opening_ownership_and_stationed_strength_are_coherent():
    world = ScenarioLoader("three-kingdoms").build_world_state("shu")
    assert world.factions["wu"].capital == "jingkou"
    assert set(world.factions["shu"].territories) == {"xinye", "jiangxia"}
    assert world.territories["hanshui"].owner_id == "zhanglu"
    assert world.territories["jiangxia"].owner_id == "shu"
    assert "nanjun" not in world.territories and "nanchang" not in world.territories
    for fid, faction in world.factions.items():
        armies = [a for a in world.armies.values() if a.faction_id == fid]
        assert sum(a.total_troops for a in armies) == faction.strength_actual
        assert 0 < sum(a.stationed_garrison for a in armies) < faction.strength_actual

    # A prior room retains its independently modeled districts and exact aliases.
    legacy = deepcopy(world.territories["yuzhang"])
    legacy.id, legacy.name = "nanchang", "南昌"
    world.territories[legacy.id] = legacy
    assert load_territory_catalog("three-kingdoms", world).resolve("南昌") == "nanchang"
    assert load_territory_catalog("three-kingdoms").resolve("南昌") == "yuzhang"


def test_fortification_is_paid_once_and_completes_after_reload():
    world = ScenarioLoader("three-kingdoms").build_world_state("shu")
    controller = EngineServices(scenario=world.scenario).turn_controller
    orders = IntentParser(None, scenario=world.scenario).parse("加固新野城防", "shu", ws=world)
    assert len(orders) == 1 and orders[0].params == {"territory": "xinye", "focus": "fortification"}
    city = world.territories["xinye"]
    initial = city.fortification
    result = controller.execute_turn(world, orders * 2, world.year, world.turn_number)
    assert [row["status"] for row in result.command_outcomes] == ["applied", "rejected"]
    assert result.command_outcomes[0]["treasury_delta"] < 0
    assert result.command_outcomes[0]["food_delta"] < 0
    assert city.fortification == initial and city.pending_fortification == 5
    world = deserialize_world_state(_serialize_world_state(world))
    controller.execute_turn(world, [], world.year, world.turn_number)
    assert world.territories["xinye"].fortification == initial + 5
    assert world.territories["xinye"].pending_fortification == 0


def test_siege_is_persisted_blockaded_and_lifted_on_withdrawal():
    world = ScenarioLoader("three-kingdoms").build_world_state("cao")
    defender = next(a for a in world.armies.values() if a.faction_id == "shu")
    defender.units = {UnitType.INFANTRY: 1000}
    world.factions["shu"].strength_actual = 1000
    controller = EngineServices(scenario=world.scenario).turn_controller
    order = IntentParser(None, scenario=world.scenario).parse("自宛城出兵三千围攻新野", "cao", ws=world)
    assert order[0].params["mode"] == "siege"
    result = controller.execute_turn(world, order, world.year, world.turn_number)
    city = world.territories["xinye"]
    assert result.battles and not result.battles[0].territory_captured
    assert city.siege_quarters == 1 and city.siege_food > 0
    assert world.factions["shu"].food > city.siege_food  # Jiangxia retains its share of faction grain
    stock = city.siege_food
    world = deserialize_world_state(_serialize_world_state(world))
    controller.execute_turn(world, [], world.year, world.turn_number)
    city = world.territories["xinye"]
    assert city.siege_quarters == 2 and 0 < city.siege_food < stock
    withdrawal = Command("withdraw", {"source_territory": "xinye", "destination": "wancheng"}, "cao")
    result = controller.execute_turn(world, [withdrawal], world.year, world.turn_number)
    assert result.command_outcomes[0]["success"]
    assert city.siege_quarters == 0 and city.siege_food == 0 and city.owner_id == "shu"
    assert world.factions["shu"].food > 0


def test_empty_city_is_captured_without_phantom_defenders():
    world = ScenarioLoader("three-kingdoms").build_world_state("cao")
    defender = next(a for a in world.armies.values() if a.faction_id == "shu")
    defender.units.clear()
    world.factions["shu"].strength_actual = 0
    controller = EngineServices(scenario=world.scenario).turn_controller
    order = Command("attack", {"source_territory": "wancheng", "target_territory": "xinye", "amount": 100}, "cao")
    result = controller.execute_turn(world, [order], world.year, world.turn_number)
    assert world.territories["xinye"].owner_id == "cao"
    assert result.battles[0].territory_captured and not result.battles[0].defender_casualties


def test_turns_returns_saved_q0_separately_for_new_and_legacy_rooms(monkeypatch):
    from types import SimpleNamespace

    import histrategy.db.models as db
    import histrategy.server.room_manager as rm

    opening = {"shu": {"population": 30_000, "troops": 10_000, "loyalty": 80, "cultivated_hectares": 5000}}
    room = SimpleNamespace(metadata={"opening_faction_stats": opening})
    monkeypatch.setattr(rm, "_get_room", lambda _: room)
    monkeypatch.setattr(rm, "_get_faction_names", lambda *args, **kwargs: {})
    monkeypatch.setattr(rm, "_get_npc_only_ids", lambda _: {"liubiao"})
    monkeypatch.setattr(db, "get_quarter_turns", lambda *args, **kwargs: [])
    monkeypatch.setattr(db, "get_latest_game_states", lambda room_id, quarter: [
        {"faction_id": "shu", "troops": 10_000, "territories": '[{"id":"xinye"}]'},
        {"faction_id": "liubiao", "troops": 60_000},
    ] if quarter == 0 else [])
    client = TestClient(create_app())
    response = client.get("/api/rooms/test/turns").json()
    assert response["turns"] == [] and response["opening_faction_stats"] == opening
    room.metadata = {}
    legacy = client.get("/api/rooms/test/turns").json()["opening_faction_stats"]
    assert set(legacy) == {"shu"} and legacy["shu"]["troops"] == 10_000
    assert "loyalty" not in legacy["shu"]


def test_normal_v2_opening_balances_eight_quarters(monkeypatch):
    from histrategy_engine.economy import QuarterlyEngine
    from histrategy_engine.world import ClimateEvent

    world = ScenarioLoader("three-kingdoms").build_world_state("shu")
    assert world.resource_units == {"food": "tonne", "treasury": "gram_gold_equivalent"}
    assert world.factions["cao"].treasury == 100_000
    assert world.factions["shu"].food == 18_000
    controller = EngineServices(scenario=world.scenario).turn_controller
    monkeypatch.setattr(controller.domestic_engine.climate, "roll_all",
                        lambda territories, *args: dict.fromkeys(territories, ClimateEvent.NORMAL))
    monkeypatch.setattr(controller.char_engine, "check_natural_death", lambda *args: False)
    monkeypatch.setattr(controller.char_engine, "check_defections", lambda *args: [])
    penalties = QuarterlyEngine(scenario=world.scenario)
    opening = {fid: deepcopy(world.factions[fid]) for fid in world.settled_faction_ids}
    for quarter in range(1, 9):
        result = controller.execute_turn(world, [], world.year, world.turn_number)
        penalties.execute_treasury_penalties(world, result, apply_to_player=True)
        assert not result.battles
        for fid, baseline in opening.items():
            faction = world.factions[fid]
            ledger = result.resource_changes[fid]
            assert not ledger["food_unmet"] and not ledger["recurring_treasury_unpaid"]
            assert faction.strength_actual == baseline.strength_actual
            assert abs(faction.morale_actual - baseline.morale_actual) <= 2
            if quarter == 1:
                assert abs(faction.food - baseline.food) <= baseline.food * .10
                assert abs(faction.treasury - baseline.treasury) <= baseline.treasury * .10
            if quarter in (4, 8):
                assert abs(faction.food - baseline.food) <= baseline.food * .04
                assert abs(faction.treasury - baseline.treasury) <= baseline.treasury * .04

    # Serialization never multiplies a saved gram balance by 1,000 a second time.
    snapshot = _serialize_world_state(world)
    restored = deserialize_world_state(snapshot)
    assert restored.resource_units == world.resource_units
    assert restored.factions["shu"].treasury == world.factions["shu"].treasury
    snapshot.pop("resource_units")
    legacy = deserialize_world_state(snapshot)
    assert legacy.resource_units == world.resource_units
    assert legacy.factions["shu"].treasury == world.factions["shu"].treasury


def test_moving_field_troops_leaves_garrison_and_can_assign_defense():
    world = ScenarioLoader("three-kingdoms").build_world_state("cao")
    controller = EngineServices(scenario=world.scenario).turn_controller
    controller.map_engine.load_territories(world.territories)
    source = next(army for army in world.armies.values() if army.faction_id == "cao" and army.location == "ye")
    before = source.stationed_garrison
    assert source.total_troops - before > 1000
    order = Command("move", {"source_territory": "ye", "destination": "changshan", "amount": 1000}, "cao")
    outcome = controller._execute_move(order, world)
    assert outcome["success"] and source.stationed_garrison == before
    destination = world.armies[outcome["army_id"]]
    assert destination.total_troops > destination.stationed_garrison
    guard = Command("defend", {"territory": destination.location, "amount": destination.total_troops}, "cao")
    assert controller._execute_move(guard, world)["success"]
    assert destination.stationed_garrison == destination.total_troops


def test_opening_climate_seed_avoids_xinye_harvest_shock_without_changing_later_weather():
    from histrategy_engine.domestic import ClimateSystem
    from histrategy_engine.world import ClimateEvent, Season

    world = ScenarioLoader("three-kingdoms").build_world_state("shu")
    controller = EngineServices(scenario=world.scenario).turn_controller
    climate = controller.domestic_engine.climate
    legacy = ClimateSystem()
    for turn, season in ((1, Season.SPRING), (2, Season.SUMMER)):
        expected = legacy.roll_all(world.territories, season, 208, turn)
        actual = climate.roll_all(world.territories, season, 208, turn)
        assert actual["xinye"] is ClimateEvent.NORMAL
        assert sum(event.food_modifier < 1 for event in actual.values()) == 1
        assert actual == climate.roll_all(dict(reversed(list(world.territories.items()))), season, 208, turn)
        assert all(climate.roll_climate(t, season, 208, turn) == legacy.roll_climate(t, season, 208, turn)
                   for t in world.territories.values())
        if turn == 1:
            assert expected["xinye"] is ClimateEvent.FLOOD
            assert actual["chaisang"] is ClimateEvent.DROUGHT
        else:
            assert actual == expected
        result = controller.execute_turn(world, [], world.year, world.turn_number)
        assert result.climate_events == actual

    assert climate.roll_all(world.territories, Season.SPRING, 209, 5) == legacy.roll_all(
        world.territories, Season.SPRING, 209, 5
    )
    for scenario in ("rome-triumvirate", "nanming"):
        other_climate = EngineServices(scenario=scenario).domestic_engine.climate
        assert other_climate.roll_all(world.territories, Season.SPRING, 208, 1) == legacy.roll_all(
            world.territories, Season.SPRING, 208, 1
        )


def test_withdraw_recalls_an_existing_assault_before_combat(monkeypatch):
    from histrategy_engine.world import Army

    monkeypatch.setenv("HISTRATEGY_ENGINE", "v2")
    world = ScenarioLoader("three-kingdoms").build_world_state("wu")
    # Reproduce the saved room's surviving expedition after several drawn battles.
    expedition = Army("expedition", "wu", "jiangkou",
                      units={UnitType.INFANTRY: 1949, UnitType.ARCHER: 802, UnitType.NAVY: 615})
    world.armies[expedition.id] = expedition
    world = deserialize_world_state(_serialize_world_state(world))
    controller = EngineServices(scenario=world.scenario).turn_controller
    rest = deepcopy(world)
    result = controller.execute_turn(rest, [Command("rest", {}, "wu")], rest.year, rest.turn_number)
    assert any(b.location == "jiangkou" and b.attacker_id == "wu" for b in result.battles)

    parser = IntentParser(None, scenario=world.scenario)
    orders = parser.parse("不再攻打江口。", "wu", ws=world)
    assert [(o.type, o.params) for o in orders] == [("withdraw", {"source_territory": "jiangkou"})]
    result = controller.execute_turn(world, orders, world.year, world.turn_number)
    receipt = next(o for o in result.command_outcomes if o["action"] == "withdraw")
    assert receipt["success"] and receipt["amount"] == 3366
    assert world.territories[receipt["to"]].owner_id == "wu"
    assert not any(b.location == "jiangkou" for b in result.battles)
    assert not any(a.faction_id == "wu" and a.location == "jiangkou" and a.total_troops
                   for a in world.armies.values())
    assert world.territories["jiangkou"].owner_id == "liubiao"
    assert not any(b.location == "jiangkou" for b in controller.execute_turn(
        world, [], world.year, world.turn_number).battles)


def test_explicit_withdrawal_guard_uses_complete_literal_statements(monkeypatch):
    from histrategy_engine.world import Army

    monkeypatch.setenv("HISTRATEGY_ENGINE", "v2")
    world = ScenarioLoader("three-kingdoms").build_world_state("wu")
    world.armies["expedition"] = Army("expedition", "wu", "jiangkou", units={UnitType.INFANTRY: 3000})
    parser = IntentParser(None, scenario=world.scenario)

    for request in (
        "不再攻打江口。暂停水利。",
        "请停止继续围攻 江口",
        "从江口撤兵",
        "  STOP ATTACKING   jiangkou  ",
        "撤离江口",
    ):
        assert parser.requested_withdrawal_sources(request, "wu", world) == ["jiangkou"]

    # A conditional, quoted statement, question, or campaign without deployed
    # troops is left to semantic interpretation instead of forced withdrawal.
    for request in (
        "如果粮草不足，不再攻打江口",
        "停止攻打江口？",
        "“撤离江口”",
        "不再攻打襄阳",
        "不再" + " " * 200_000,
        "从" + "从a" * 100_000,
        " " * 200_000,
    ):
        assert parser.requested_withdrawal_sources(request, "wu", world) == []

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
    assert world.factions["shu"].territories == ["xinye"]
    assert world.territories["hanshui"].owner_id == "zhanglu"
    assert world.territories["jiangxia"].owner_id == "liubiao"
    assert "nanjun" not in world.territories and "nanchang" not in world.territories
    for fid, faction in world.factions.items():
        assert sum(a.total_troops for a in world.armies.values() if a.faction_id == fid) == faction.strength_actual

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
    assert world.factions["shu"].food == 0  # all of its remaining grain is isolated in its only city
    stock = city.siege_food
    world = deserialize_world_state(_serialize_world_state(world))
    controller.execute_turn(world, [], world.year, world.turn_number)
    city = world.territories["xinye"]
    assert city.siege_quarters == 2 and 0 < city.siege_food < stock
    withdrawal = Command("move", {"source_territory": "xinye", "destination": "wancheng"}, "cao")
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

"""Multi-turn engine wiring audit; live advisor behavior is tested separately."""

import sys
from collections import Counter
from copy import deepcopy

from histrategy.engine.scenario_loader import ScenarioLoader
from histrategy.engine.services import EngineServices


def test_v2_four_turns_execute_economy_and_policy_effects(monkeypatch):
    monkeypatch.setenv("HISTRATEGY_ENGINE", "v2")
    ws = ScenarioLoader("three-kingdoms").build_world_state("shu")
    control = deepcopy(ws)
    services = EngineServices(None)
    other = EngineServices(None)
    counts = Counter()

    def profile(frame, event, arg):
        if event == "call" and frame.f_globals.get("__name__", "").startswith("histrategy_engine."):
            counts[(frame.f_globals["__name__"], frame.f_code.co_name)] += 1

    previous = sys.getprofile()
    results = []
    try:
        for turn in range(1, 5):
            counts.clear()
            sys.setprofile(profile)
            result = services.turn_controller.execute_turn(
                ws,
                [{"type": "enact_policy", "faction_id": "shu", "params": {"policy_id": "emergency_taxation"}}]
                if turn == 1
                else [],
                year=ws.year,
                turn_number=turn,
            )
            sys.setprofile(previous)
            other.turn_controller.execute_turn(control, [], year=control.year, turn_number=turn)
            assert counts[("histrategy_engine.turn", "execute_turn")] == 1
            assert counts[("histrategy_engine.domestic", "process_season")] == 1
            assert counts[("histrategy_engine.policies", "prepare_policies")] == 1
            assert result.resource_changes
            assert ws.turn == control.turn
            results.append(result)
    finally:
        sys.setprofile(previous)
    assert any(e["status"] == "enacted" for e in results[0].policy_events)
    assert any(e.get("treasury_delta", 0) > 0 for e in results[1].policy_events)
    assert any(e["status"] == "expired" for e in results[2].policy_events)
    assert not results[3].policy_events
    assert ws.factions["shu"].treasury != control.factions["shu"].treasury


def test_v2_adjacent_attack_reaches_battle(monkeypatch):
    monkeypatch.setenv("HISTRATEGY_ENGINE", "v2")
    ws = ScenarioLoader("three-kingdoms").build_world_state("shu")
    assert "wancheng" in ws.territories["xinye"].neighbors
    services = EngineServices(None)
    result = services.turn_controller.execute_turn(
        ws,
        [
            {
                "type": "attack",
                "faction_id": "shu",
                "params": {"source_territory": "xinye", "target_territory": "wancheng", "amount": 5000},
            }
        ],
        year=ws.year,
        turn_number=1,
    )
    assert result.battles, "An adjacent attack silently produced no battle"


def test_partial_transfer_uses_explicit_source_and_preserves_total_troops():
    from histrategy_engine.world import Command

    ws = ScenarioLoader("three-kingdoms").build_world_state("shu")
    services = EngineServices(None)
    services.map_engine.load_territories(ws.territories)

    def at(tid):
        return sum(a.total_troops for a in ws.armies.values() if a.faction_id == "shu" and a.location == tid)

    before = (at("xinye"), at("jiangxia"))
    result = services.turn_controller._execute_move(
        Command(
            type="move",
            faction_id="shu",
            params={
                "source_territory": "xinye",
                "destination": "jiangxia",
                "amount": 1000,
                "unit_type": "infantry",
            },
        ),
        ws,
    )
    assert result["success"] and result["from"] == "xinye"
    assert result["amount"] == 1000
    assert (at("xinye"), at("jiangxia")) == (before[0] - 1000, before[1] + 1000)


def test_failed_transfer_is_atomic_and_receipt_explains_why():
    from histrategy_engine.world import Command

    from histrategy.engine.settlement_receipt import build_settlement_receipt, render_receipt_section

    ws = ScenarioLoader("three-kingdoms").build_world_state("shu")
    services = EngineServices(None)
    services.map_engine.load_territories(ws.territories)
    before = deepcopy(ws.armies)
    cmd = Command(
        type="attack",
        faction_id="shu",
        params={
            "source_territory": "xinye",
            "target_territory": "wancheng",
            "amount": 1000000,
        },
    )
    outcome = services.turn_controller._execute_move(cmd, ws)
    assert not outcome["success"] and outcome["reason"] == "insufficient_troops"
    assert ws.armies == before
    result = services.turn_controller.execute_turn(ws, [cmd], year=ws.year, turn_number=1)
    receipt = build_settlement_receipt(ws, 1, {}, baseline=result)
    assert any(c.get("reason") == "insufficient_troops" for c in receipt["command_outcomes"])
    assert "Insufficient troops" in render_receipt_section(receipt, ws, is_en=True)


def test_v2_food_shortage_is_not_replaced_by_proportional_floor(monkeypatch):
    from types import SimpleNamespace

    from histrategy.engine.quarterly_resolver import QuarterlyResolver
    from histrategy.server.room_manager import _capture_faction_state

    monkeypatch.setenv("HISTRATEGY_ENGINE", "v2")
    ws = ScenarioLoader("three-kingdoms").build_world_state("shu")
    ws.factions["shu"].food = 100
    before = _capture_faction_state(ws)
    resolver = QuarterlyResolver(turn_controller=EngineServices(None).turn_controller)
    room = SimpleNamespace(
        id="food-audit", scenario="three-kingdoms", quarter_number=0, active_slots=lambda: [], turn_summaries=[]
    )
    resolver.resolve(room, ws, {}, guardrail_pre_state=before)
    assert ws.factions["shu"].food == 0


def test_map_refreshes_and_unreachable_transfer_does_not_remove_troops():
    from histrategy_engine.world import Command

    ws = ScenarioLoader("three-kingdoms").build_world_state("shu")
    services = EngineServices(None)
    services.turn_controller.execute_turn(ws, [], year=ws.year, turn_number=1)
    # Change topology after the initial binding; the next turn must use the live graph.
    for territory in ws.territories.values():
        territory.neighbors = []
    result = services.turn_controller.execute_turn(
        ws,
        [
            Command(
                type="move",
                faction_id="shu",
                params={
                    "source_territory": "xinye",
                    "destination": "jiangxia",
                    "amount": 100,
                },
            )
        ],
        year=ws.year,
        turn_number=2,
    )
    order = next(c for c in result.command_outcomes if c.get("command_type") == "move")
    assert not order["success"] and order["reason"] == "无法到达目的地"
    assert not any(a.id.startswith("order_") for a in ws.armies.values())
    assert services.map_engine.get_neighbors("xinye") == []


def test_single_player_api_four_attacks_persist_battles_and_survive_reload(tmp_path, monkeypatch):
    import json
    import uuid

    from fastapi.testclient import TestClient

    from histrategy.db import connection, models
    from histrategy.engine.settlement_receipt import territory_troop_snapshot
    from histrategy.server import room_manager
    from histrategy.server.api import create_app
    from histrategy.server.council import state_hash

    monkeypatch.setenv("HISTRATEGY_ENGINE", "v2")
    monkeypatch.setattr(connection, "DATABASE_URL", f"sqlite:///{tmp_path / 'campaign.db'}")
    monkeypatch.setattr(connection, "_IS_SQLITE", True)
    monkeypatch.setattr(connection, "_SCHEMA_LOADED", False)
    monkeypatch.setattr(room_manager, "_get_llm", lambda: None)
    monkeypatch.setattr(room_manager, "_check_rate_limit", lambda _: True)

    def npc_orders(room):
        slots = {s.faction_id: s for s in room.ai_slots() if s.is_active}
        for fid, slot in slots.items():
            orders = [{"type": "rest", "params": {}, "faction_id": fid}]
            if fid == "cao":
                orders = [{"type": "recruit", "params": {
                    "territory": "xuchang", "unit_type": "infantry", "amount": 100,
                }}]
            elif fid == "wu":
                orders = [{"type": "negotiate", "params": {"target_faction": "shu", "action": "form_alliance"}},
                          {"type": "move", "params": {
                              "source_territory": "chaisang", "destination": "jiangxia", "amount": 100,
                          }}]
            slot.submit_decision("Scripted recruitment or allied reinforcement", orders)
        room_manager._persist_npc_decisions(room, slots)

    monkeypatch.setattr(room_manager, "_trigger_npc_decisions", npc_orders)
    connection.init_db()
    with TestClient(create_app()) as client:
        start = client.post(
            "/api/single-player/start",
            json={
                "scenario": "three-kingdoms",
                "faction": "shu",
                "lang": "zh",
            },
        ).json()
        rid = start["game_id"]
        opening_stats = client.get(f"/api/rooms/{rid}/turns").json()["opening_faction_stats"]
        assert opening_stats["shu"]["troops"] == 20_000
        assert opening_stats["shu"]["territories"] == 2
        assert opening_stats["shu"]["cultivated_hectares"] > 0
        for quarter in range(1, 5):
            room = room_manager._get_room(rid)
            troops_before = territory_troop_snapshot(room.world_state)
            sid = str(uuid.uuid4())
            commands = [
                {
                    "type": "attack",
                    "params": {
                        "source_territory": "xinye",
                        "target_territory": "wancheng",
                        "amount": 250,
                        "unit_type": "infantry",
                    },
                    "source_text": "player-confirmed attack",
                    "notes": "audit",
                }
            ]
            connection.execute_write(
                "INSERT INTO council_proposal "
                "(id,room_id,faction_id,quarter_number,state_hash,tier,title,decision,commands) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    sid,
                    rid,
                    "shu",
                    room.quarter_number,
                    state_hash(room),
                    "custom",
                    "攻宛城",
                    "以二百五十步兵攻宛城",
                    json.dumps(commands),
                ),
            )
            result = client.post(
                f"/api/single-player/{rid}/command",
                json={
                    "decision": "攻宛城",
                    "suggestion_id": sid,
                    "lang": "zh",
                },
            ).json()
            assert result["ok"], result
            reloaded = room_manager._get_room(rid)
            assert reloaded.quarter_number == quarter
            record = models.get_quarter_turns(rid, limit=1)[0]
            baseline = record["baseline_result"]
            baseline = json.loads(baseline) if isinstance(baseline, str) else baseline
            assert baseline["battles"], f"Quarter {quarter} attack did not enter combat"
            assert any(c.get("action") == "attack" and c.get("success") for c in baseline["command_outcomes"])
            assert not any({b["attacker_id"], b["defender_id"]} == {"wu", "shu"} for b in baseline["battles"])
            npc_recruits = [c for c in baseline["command_outcomes"]
                            if c.get("faction") == "cao" and c.get("action") == "recruit"]
            assert len(npc_recruits) == 1 and npc_recruits[0]["status"] == "applied"
            macro = record["macro_delta"]
            macro = json.loads(macro) if isinstance(macro, str) else macro
            saved_troops = macro["settlement_receipt"]["territory_troops"]
            assert saved_troops["before"] == troops_before
            assert saved_troops["after"] == territory_troop_snapshot(reloaded.world_state)
            replay = client.get(f"/api/rooms/{rid}/turns?limit=1").json()["turns"][0]["settlement"]["replay_map"]
            assert replay["before"]["troops"]["xinye"] == troops_before["xinye"]
            assert replay["after"]["troops"]["xinye"] == saved_troops["after"]["xinye"]
            assert any(
                movement["faction"] == "shu" and movement["path"] == ["xinye", "wancheng"]
                for movement in replay["movements"]
            )
            metrics = macro["settlement_receipt"]["command_metrics"]
            assert metrics["by_faction"]["cao"]["accepted"] == 1
            assert metrics["by_faction"]["cao"]["rejection_rate"] == 0
            assert metrics["by_source"]["human"]["submitted"] == 1
            assert metrics["total"]["missing_receipt"] == 0


def test_character_engine_binds_live_governors_and_changes_production():
    ws = ScenarioLoader("three-kingdoms").build_world_state("shu")
    governor = next(c for c in ws.characters.values() if c.faction_id == "shu")
    governor.is_governor = True
    governor.location = "xinye"
    governor.politics = 100
    ws.factions["shu"].food = 100000
    control = deepcopy(ws)
    control.characters[governor.id].politics = 0
    services = EngineServices(None)
    services.turn_controller.execute_turn(ws, [], year=ws.year, turn_number=1)
    EngineServices(None).turn_controller.execute_turn(control, [], year=control.year, turn_number=1)
    assert services.char_engine.get(governor.id) is governor
    assert services.char_engine.get_governor_bonus("xinye", "shu") == 1.5
    assert ws.factions["shu"].food > control.factions["shu"].food


def test_overwhelming_attack_changes_owner_receipt_and_reloaded_world():
    from histrategy_engine.world import UnitType

    from histrategy.db.models import _serialize_world_state, deserialize_world_state
    from histrategy.engine.settlement_receipt import build_settlement_receipt, ownership_snapshot

    ws = ScenarioLoader("three-kingdoms").build_world_state("shu")
    source = next(a for a in ws.armies.values() if a.faction_id == "shu" and a.location == "xinye")
    # Explicit control fixture: verify capture mechanics independently of live model choices.
    source.units = {UnitType.INFANTRY: 100000}
    ws.factions["shu"].food = 1000000
    ws.factions["shu"].strength_actual = sum(a.total_troops for a in ws.armies.values() if a.faction_id == "shu")
    owners = ownership_snapshot(ws)
    services = EngineServices(None)
    baseline = services.turn_controller.execute_turn(
        ws,
        [
            {
                "type": "attack",
                "faction_id": "shu",
                "params": {
                    "source_territory": "xinye",
                    "target_territory": "wancheng",
                    "amount": 90000,
                    "unit_type": "infantry",
                },
            }
        ],
        year=ws.year,
        turn_number=1,
    )
    assert ws.territories["wancheng"].owner_id == "shu"
    assert any(b.territory_captured for b in baseline.battles)
    receipt = build_settlement_receipt(ws, 1, owners, baseline=baseline)
    assert {"territory": "wancheng", "attacker": "shu", "defender": "cao"} in receipt["captures"]
    reloaded = deserialize_world_state(_serialize_world_state(ws))
    assert reloaded.territories["wancheng"].owner_id == "shu"
    assert "wancheng" in reloaded.factions["shu"].territories

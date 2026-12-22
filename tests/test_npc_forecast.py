"""P0/P1 regressions from the four-quarter Three Kingdoms playtest."""

import json
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import pytest
from histrategy_engine.world import WorldStateSnapshot

from histrategy.db import connection
from histrategy.engine.npc_decision_cache import singleflight_decision
from histrategy.engine.npc_forecast import NPCForecast, normalize_v2_orders, observation_hash
from histrategy.engine.scenario_loader import ScenarioLoader
from histrategy.llm.npc_decision_engine import NPCDecisionEngine


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setenv("HISTRATEGY_ENGINE", "v2")
    return ScenarioLoader("three-kingdoms").build_world_state("shu")


def test_forecast_is_reproducible_private_and_pure(world, monkeypatch):
    monkeypatch.setenv("HISTRATEGY_NPC_FORECAST_HORIZON", "1")
    world.factions["wu"].treasury = 987654321
    before = WorldStateSnapshot.from_world_state(world).to_dict()
    rng_before = random.getstate()
    forecast = NPCForecast(world, "cao").build()
    assert forecast.prompt() == NPCForecast(world, "cao").build().prompt()
    assert WorldStateSnapshot.from_world_state(world).to_dict() == before
    assert random.getstate() == rng_before
    other = deepcopy(world)
    other.factions["wu"].treasury += 1234
    other.factions["wu"].strength_actual += 30000
    assert observation_hash(other, "cao") == forecast.state_hash
    assert "987654321" not in forecast.prompt()

    class Model:
        is_available = True

        def chat_structured(self, messages, **kwargs):
            marker = "One-quarter V2 forecast (conditional estimates computed by the engine):\n"
            assert "987654321" not in messages[1]["content"]
            packet = json.loads(messages[1]["content"].split(marker)[1])
            assert packet["horizon_quarters"] == 1
            assert packet["rules_version"]
            assert set(packet["candidates"][0]["forecast"]) == {"normal", "adverse"}
            return {"candidate_id": "hold", "decision": "维持现状"}

    assert NPCDecisionEngine(Model()).generate(world, "cao") == ("维持现状", [])


@pytest.mark.parametrize(
    "kind,params",
    [
        ("attack", {"source_territory": "wancheng", "target_territory": "xinye", "amount": 30000, "unit_type": "all"}),
        ("move", {"source_territory": "xuchang", "destination": "wancheng", "amount": 20000, "unit_type": "infantry"}),
    ],
)
def test_cao_local_troop_budget(world, kind, params):
    planner = NPCForecast(world, "cao").build()
    candidate = planner.evaluate("bad", "Oversized", [{"type": kind, "params": params}], planner.candidates[0])
    assert not candidate.eligible
    assert any("insufficient_troops" in reason for reason in candidate.reasons)
    march = next(c for c in planner.eligible if any(o["type"] == "move" for o in c.commands))
    assert march.forecasts["normal"]["outcomes"][0]["status"] == "applied"


def test_wu_cannot_spend_its_last_payroll_reserve(world):
    world.factions["wu"].treasury = 5855
    planner = NPCForecast(world, "wu").build()
    candidate = planner.evaluate(
        "bad",
        "Commerce",
        [
            {"type": "develop", "params": {"territory": "jianye", "focus": "commerce"}},
        ],
        planner.candidates[0],
    )
    assert candidate.forecasts["normal"]["outcomes"][0]["status"] == "applied"
    assert not candidate.eligible
    assert "normal: inadequate_treasury_reserve" in candidate.reasons
    assert any(c.eligible and c.id != "hold" for c in planner.candidates)


def test_old_orders_are_mapped_or_rejected(world):
    raw = [
        {"type": "diplomacy", "params": {"target_faction": "wu", "action": "friendship"}},
        {"type": "negotiate", "params": {"target_faction": "wu", "action": "threaten"}},
        {"type": "military_posture", "params": {"stance": "defensive"}},
    ]
    original = deepcopy(raw)
    orders, rejected = normalize_v2_orders(world, "shu", raw)
    assert [o["type"] for o in orders] == ["negotiate"]
    assert orders[0]["params"]["action"] == "improve_relations"
    assert len(rejected) == 2
    assert raw == original


def test_singleflight_reuses_result_across_concurrent_requests(world, monkeypatch, tmp_path):
    monkeypatch.setattr(connection, "DATABASE_URL", f"sqlite:///{tmp_path / 'npc.db'}")
    monkeypatch.setattr(connection, "_IS_SQLITE", True)
    monkeypatch.setattr(connection, "_SCHEMA_LOADED", False)
    connection.init_db()
    connection.execute_write("INSERT INTO game_room (id) VALUES ('npc-test')")
    barrier = threading.Barrier(2)
    calls = []

    def generate():
        calls.append(True)
        time.sleep(0.2)
        return "hold", []

    def worker():
        barrier.wait()
        return singleflight_decision(world, "npc-test", 1, "cao", generate)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: worker(), range(2)))
    assert results == [("hold", []), ("hold", [])]
    assert len(calls) == 1


def test_frontline_intelligence_preserves_foreign_allied_armies(world):
    from histrategy_engine.world import Army, UnitType, sync_faction_territories

    from histrategy.engine.npc_forecast import observation, validate_cached_orders

    world.territories["xinye"].owner_id = "cao"
    for tid in ("changsha", "guiyang", "lingling", "wuling"):
        world.territories[tid].owner_id = "shu"
    sync_faction_territories(world)
    world.armies = {
        "cao_field": Army("cao_field", "cao", "xinye", units={UnitType.INFANTRY: 21000}, garrison_troops=0),
        "shu_field": Army("shu_field", "shu", "jiangxia", units={UnitType.INFANTRY: 16000}),
        "wu_relief": Army("wu_relief", "wu", "jiangxia", units={UnitType.NAVY: 22000}),
        "wu_hidden": Army("wu_hidden", "wu", "kuaiji", units={UnitType.INFANTRY: 15000}),
    }
    world.factions["cao"].strength_actual = 21000
    projected = observation(world, "cao")
    assert sum(a.total_troops for a in projected.armies.values() if a.location == "jiangxia") == 38000
    assert "wu" in projected.factions["shu"].allies
    revised = deepcopy(world)
    revised.armies["wu_hidden"].units[UnitType.INFANTRY] += 99999
    assert observation_hash(revised, "cao") == observation_hash(world, "cao")
    orders = [{"type": "attack", "params": {"source_territory": "xinye",
                                           "target_territory": "jiangxia", "amount": 21000}}]
    candidate = NPCForecast(world, "cao").evaluate("old", "Old attack", orders)
    assert candidate.forecasts["normal"]["battles"][0]["result"] == "decisive_defeat"
    assert validate_cached_orders(world, "cao", orders).id != "cached"


def test_npc_settlement_memory_includes_actual_battle_and_campaign_losses():
    from histrategy.engine.settlement_receipt import npc_settlement_memory

    battle = {"attacker": "cao", "defender": "shu", "combat_result": "DEFEAT",
              "attacker_losses": 13623, "allied_defender_losses": [{"faction": "wu", "troops_lost": 2549}]}
    disease = {"faction": "cao", "territory": "jiangxia", "troops_lost": 1403}
    receipt = {"battles": [battle], "campaign_losses": [disease]}
    for fid in ("cao", "shu", "wu"):
        assert npc_settlement_memory(receipt, fid)["battles"] == [battle]
    assert npc_settlement_memory(receipt, "cao")["campaign_losses"] == [disease]
    assert not npc_settlement_memory(receipt, "liuzhang")["battles"]

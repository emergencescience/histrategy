"""Regression coverage for authoritative ownership, receipts, and faction-state factors."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from histrategy_engine.military import MilitaryEngine
from histrategy_engine.settlement_factors import (
    conscript_with_resources,
    economy_support_effect,
    public_support_index,
    recruitment_factor,
    tax_realization_factor,
)
from histrategy_engine.turn import TurnController
from histrategy_engine.world import Army, Command, FactionState, Territory, UnitType, WorldState

from histrategy.db import connection, init_db, models
from histrategy.engine.quarterly_engine import QuarterlyEngine
from histrategy.engine.quarterly_resolver import QuarterlyResolver
from histrategy.engine.settlement_receipt import RECEIPT_KEY, build_settlement_receipt, receipt_narrative_facts
from histrategy.engine.state_applier import StateApplier
from histrategy.llm.narrative import NarrativeEngine
from histrategy.llm.narrative_context import format_baseline_for_narrative
from histrategy.server import room_manager
from histrategy.server.api import create_app


@pytest.fixture
def client(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'settlement.db'}"
    monkeypatch.setenv("HISTRATEGY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HISTRATEGY_ENGINE", "v3")
    monkeypatch.setattr(connection, "DATABASE_URL", url)
    monkeypatch.setattr(connection, "_IS_SQLITE", True)
    monkeypatch.setattr(connection, "_SCHEMA_LOADED", False)
    monkeypatch.setattr(room_manager, "_get_llm", lambda: None)
    monkeypatch.setattr(room_manager, "_check_rate_limit", lambda _: True)
    init_db()
    with TestClient(create_app(llm_provider=None)) as local_client:
        yield local_client


def _start(client):
    response = client.post("/api/single-player/start", json={"faction": "shu", "scenario": "three-kingdoms"})
    assert response.status_code == 200
    return response.json()["game_id"]


def _settle(client, room_id):
    response = client.post(
        f"/api/single-player/{room_id}/command",
        json={"decision": "固守新野", "suggestion_id": _persist_defend_proposal(room_id)},
    )
    assert response.json()["ok"], response.json()


def _battle_world():
    ws = WorldState(year=200, turn_number=1)
    ws.factions = {
        "attacker": FactionState(
            id="attacker",
            name="Attacker",
            ruler_id="a",
            strength_actual=100000,
            morale_actual=80,
            territories=["home"],
        ),
        "defender": FactionState(
            id="defender", name="Defender", ruler_id="d", strength_actual=1000, morale_actual=50, territories=["city"]
        ),
    }
    ws.territories = {
        "home": Territory(id="home", name="Home", owner_id="attacker", neighbors=["city"]),
        "city": Territory(id="city", name="City", owner_id="defender", neighbors=["home"]),
    }
    return ws


def test_vacant_city_occupation_is_distinct_from_combat():
    from histrategy_engine.map import MapEngine
    from histrategy_engine.world import BattleResult

    ws = _battle_world()
    ws.armies["occupier"] = Army(
        id="occupier", faction_id="attacker", location="city", units={UnitType.INFANTRY: 100}
    )
    controller = TurnController(MapEngine(ws.territories), None, None, MilitaryEngine(), None)
    before = {"home": "attacker", "city": "defender"}

    battles = controller._resolve_all_battles(ws)
    (occupation,) = battles
    assert occupation.result is BattleResult.UNOPPOSED_OCCUPATION
    assert occupation.territory_captured
    assert ws.territories["city"].owner_id == "attacker"
    assert not occupation.attacker_casualties and not occupation.defender_casualties

    baseline = SimpleNamespace(battles=battles)
    receipt = build_settlement_receipt(ws, 1, before, baseline=baseline)
    assert receipt["battles"][0]["status"] == "unopposed_occupation"
    assert receipt["casualties"]["troops_lost"] == 0
    assert receipt["captures"] == [{"territory": "city", "attacker": "attacker", "defender": "defender"}]
    assert "无抵抗占领" in format_baseline_for_narrative(baseline)
    report = NarrativeEngine(language="zh").generate_global_narrative(ws, {}, baseline, settlement_receipt=receipt)
    assert "无抵抗占领" in report
    assert "已记录战损" not in report

    # The occupation still occurred if another faction reclaimed the city this quarter.
    ws.territories["city"].owner_id = "defender"
    reversed_receipt = build_settlement_receipt(ws, 1, before, baseline=baseline)
    assert not reversed_receipt["captures"]
    assert not reversed_receipt["failed_captures"]
    assert reversed_receipt["battles"][0]["status"] == "unopposed_occupation"


def test_room_turns_labels_new_and_legacy_occupations(client):
    room_id = _start(client)
    legacy = {"battle_id": "occupation-city-1", "location": "city", "result": "victory",
              "attacker_id": "shu", "defender_id": "cao", "territory_captured": True}
    new = dict(legacy, battle_id="occupation-city-2", result="unopposed_occupation")
    without_casualties = dict(legacy, battle_id="battle_city", attacker_casualties={}, defender_casualties={})
    models.save_quarter_turn(room_id, 1, 207, "春", {}, baseline_result={"battles": [legacy, without_casualties]})
    models.save_quarter_turn(room_id, 2, 207, "夏", {}, baseline_result={"battles": [new]})

    response = client.get(f"/api/rooms/{room_id}/turns")
    assert response.status_code == 200
    turns = {turn["quarter_number"]: turn for turn in response.json()["turns"]}
    for quarter in (1, 2):
        assert turns[quarter]["settlement"]["unopposed_occupations"] == [
            {"territory": "city", "attacker": "shu", "defender": "cao"}
        ]
    assert json.loads(models.get_quarter_turns(room_id)[1]["baseline_result"])["battles"][0]["result"] == "victory"


@pytest.mark.parametrize("strength,captured", [(100000, True), (100, False)])
def test_receipt_uses_post_applier_ownership_and_excludes_prose(strength, captured):
    ws = _battle_world()
    ws.factions["attacker"].strength_actual = strength
    # An owned territory does not need real adjacency for this fixture when force permits.
    for territory in ws.territories.values():
        territory.neighbors = ["city"]
    before = {"home": "attacker", "city": "defender"}
    delta = {
        "battle_results": [
            {
                "location": "City",
                "attacker": "Attacker",
                "defender": "Defender",
                "territory_captured": True,
                "result": "capture",
                "narrative": "The attacker conquered the city.",
                "casualties": {},
            }
        ]
    }
    summary = StateApplier.apply_macro_delta(delta, ws)
    receipt = build_settlement_receipt(ws, 1, before, delta, applied_summary=summary)

    assert receipt["captures"] == (
        [{"territory": "city", "attacker": "attacker", "defender": "defender"}] if captured else []
    )
    assert receipt["battles"][0]["captured"] is captured
    assert receipt["final_owners"]["city"] == ("attacker" if captured else "defender")
    assert receipt["casualties"]["troops_lost"] > 0
    assert "narrative" not in str(receipt)
    assert "narrative" not in str(receipt_narrative_facts(receipt, ws))


@pytest.mark.parametrize("strength,expected", [(100000, "Ownership changed"), (100, "CAPTURE BLOCKED")])
def test_receipt_projection_is_shared_by_stream_and_saved_narrative(strength, expected):
    ws = _battle_world()
    ws.factions["attacker"].strength_actual = strength
    for territory in ws.territories.values():
        territory.neighbors = ["city"]
    delta = {
        "battle_results": [
            {"location": "city", "attacker": "attacker", "defender": "defender", "narrative": "captured city"}
        ]
    }
    summary = StateApplier.apply_macro_delta(delta, ws)
    receipt = build_settlement_receipt(ws, 1, {"home": "attacker", "city": "defender"}, delta, applied_summary=summary)
    prompts = []

    class FakeLLM:
        is_available = True

        def chat(self, messages, **_kwargs):
            pytest.fail("The deterministic fallback must not invoke the model")

        def chat_stream(self, messages, **_kwargs):
            prompts.append(messages)
            assert _kwargs["metadata"]["category"] == "global_narrative"
            yield "Court messengers report: "
            yield expected

    engine = NarrativeEngine(llm_adapter=FakeLLM(), language="en")
    saved = engine.generate_global_narrative(ws, {}, SimpleNamespace(battles=[]), delta, settlement_receipt=receipt)
    streamed = "".join(
        engine.generate_global_narrative_stream(
            ws,
            {},
            SimpleNamespace(battles=[]),
            delta,
            settlement_receipt=receipt,
        )
    )
    assert streamed == "Court messengers report: " + expected
    assert len(prompts) == 1
    assert prompts[0][1]["content"] == saved
    assert expected in saved
    assert "captured city" not in str(prompts)
    assert "conquered" not in str(prompts)
    assert "good weather" not in saved
    # Frozen state facts survive a later-quarter mutation.
    frozen_strength = receipt["faction_states"]["attacker"]["strength"]
    ws.factions["attacker"].strength_actual = 1
    assert frozen_strength > 1
    assert receipt_narrative_facts(receipt, ws)["faction_states"]["attacker"]["strength"] == frozen_strength


@pytest.mark.parametrize("partial", [False, True])
def test_failed_narrative_stream_delivers_settlement_fallback(partial):
    ws = _battle_world()
    receipt = build_settlement_receipt(ws, 1, {"home": "attacker", "city": "defender"})

    class FailingModel:
        is_available = True

        def chat_stream(self, *_args, **_kwargs):
            if partial:
                yield "本季战报"
            raise TimeoutError("provider stopped")

    engine = NarrativeEngine(FailingModel())
    report = engine.generate_global_narrative(ws, {}, None, settlement_receipt=receipt)
    streamed = "".join(engine.generate_global_narrative_stream(ws, {}, None, settlement_receipt=receipt))
    if partial:
        assert streamed.startswith("本季战报\n\n【史官战报中断")
        assert streamed.endswith(report)
    else:
        assert streamed == report


def test_receipt_and_ownership_survive_restart_and_next_quarter(client, monkeypatch):
    room_id = _start(client)
    execute_baseline = QuarterlyResolver._execute_baseline

    def capture(resolver, ws, commands, room):
        baseline = execute_baseline(resolver, ws, commands, room)
        ws.factions["cao"].morale_actual = 0
        StateApplier.apply_macro_delta(
            {
                "battle_results": [
                    {
                        "location": "wancheng",
                        "attacker": "shu",
                        "defender": "cao",
                        "territory_captured": True,
                    }
                ]
            },
            ws,
        )
        return baseline

    monkeypatch.setattr(QuarterlyResolver, "_execute_baseline", capture)
    _settle(client, room_id)
    # Restart from the persisted room rather than retaining the in-memory instance.
    world = models.load_room(room_id).world_state
    assert world.territories["wancheng"].owner_id == "shu"
    row = models.get_quarter_turns(room_id)[0]
    macro_delta = row["macro_delta"]
    if isinstance(macro_delta, str):
        macro_delta = json.loads(macro_delta)
    receipt = macro_delta[RECEIPT_KEY]
    assert receipt["quarter_turn"] == 1
    assert receipt["final_owners"]["wancheng"] == "shu"
    status = client.get(f"/api/rooms/{room_id}/status").json()
    assert status["territory_owners"]["wancheng"] == "shu"
    snapshot_owners = {}
    for faction in models.get_latest_game_states(room_id, 1):
        territories = faction["territories"]
        if isinstance(territories, str):
            territories = json.loads(territories)
        snapshot_owners.update({item["id"]: faction["faction_id"] for item in territories})
    assert snapshot_owners == receipt["final_owners"]
    _settle(client, room_id)
    assert client.get(f"/api/rooms/{room_id}/status").json()["territory_owners"]["wancheng"] == "shu"


@pytest.mark.parametrize("corruption", ["missing", "malformed"])
def test_map_fails_closed_without_scenario_owner_fallback(client, corruption):
    room_id = _start(client)
    if corruption == "missing":
        connection.execute_write("DELETE FROM game_state WHERE room_id = ? AND quarter_number = 0", (room_id,))
    else:
        connection.execute_write(
            "UPDATE game_state SET territories = ? WHERE room_id = ? AND faction_id = 'shu'",
            ("not-json", room_id),
        )
    status = client.get(f"/api/rooms/{room_id}/status").json()
    assert status["territory_owners"] == {}
    assert status["ownership_error"]


def test_landless_settled_faction_still_has_current_quarter_row(client, monkeypatch):
    execute_baseline = QuarterlyResolver._execute_baseline

    def lose_all(resolver, ws, commands, room):
        baseline = execute_baseline(resolver, ws, commands, room)
        for tid in list(ws.factions["shu"].territories):
            ws.territories[tid].owner_id = "cao"
            ws.factions["cao"].territories.append(tid)
        ws.factions["shu"].territories = []
        return baseline

    monkeypatch.setattr(QuarterlyResolver, "_execute_baseline", lose_all)
    room_id = _start(client)
    _settle(client, room_id)
    snapshot = models.get_game_state(room_id, 1, "shu")
    territories = snapshot["territories"]
    assert snapshot is not None
    assert (json.loads(territories) if isinstance(territories, str) else territories) == []
    status = client.get(f"/api/rooms/{room_id}/status").json()
    assert status["territory_owners"]
    assert "shu" not in status["territory_owners"].values()


@pytest.mark.parametrize("stat,expected", [(0, 0.5), (50, 1.0), (100, 1.5), (-20, 0.5), (120, 1.5)])
def test_faction_factor_bounds(stat, expected):
    assert tax_realization_factor(stat, stat) == expected
    assert recruitment_factor(stat, stat) == expected
    assert -1 <= economy_support_effect(stat) <= 1
    assert economy_support_effect(0) == -1
    assert economy_support_effect(100) == 1


def _recruit_controller():
    controller = object.__new__(TurnController)
    controller.military_engine = MilitaryEngine()
    controller._territory_recruitment_budgets = {}
    ws = WorldState()
    ws.factions["f"] = FactionState(id="f", ruler_id="r", name="F", treasury=100000, food=100000, strength_actual=0)
    ws.territories["t"] = Territory(id="t", name="T", owner_id="f", population=100000)
    return controller, ws


def test_recruitment_uses_bounded_factors_and_actual_returned_amount():
    controller, ws = _recruit_controller()
    ws.factions["f"].morale_actual = ws.factions["f"].economy_actual = 100
    command = Command(faction_id="f", type="recruit", params={"territory": "t", "amount": 1000})
    outcome = controller._execute_domestic(command, ws, {})
    assert outcome["requested"] == 1000 and outcome["amount"] == 1500
    assert outcome["status"] == "applied" and outcome["treasury_delta"] == -4500
    # The 5% population cap is 5,000; the 1.5x factor applies to the smaller request.
    assert ws.factions["f"].strength_actual == 1500
    assert ws.factions["f"].treasury == 95500
    assert ws.factions["f"].food == 98500
    assert ws.territories["t"].population == 98500


def test_recruitment_population_cap_follows_bounded_factor():
    controller, ws = _recruit_controller()
    ws.factions["f"].morale_actual = ws.factions["f"].economy_actual = 100
    command = Command(faction_id="f", type="recruit", params={"territory": "t", "amount": 10000})
    controller._execute_domestic(command, ws, {})
    assert ws.factions["f"].strength_actual == 5000
    assert ws.factions["f"].treasury == 85000
    assert ws.factions["f"].food == 95000
    assert ws.territories["t"].population == 95000


def test_factor_adjusted_recruits_share_one_quarter_budget():
    controller, ws = _recruit_controller()
    faction = ws.factions["f"]
    faction.morale_actual = faction.economy_actual = 100
    command = Command(faction_id="f", type="recruit", params={"territory": "t", "amount": 2000})
    ledger = {}
    for _ in range(3):
        controller._execute_domestic(command, ws, ledger)
    assert faction.strength_actual == 5000
    assert faction.treasury == 85000
    assert faction.food == 95000
    assert ws.territories["t"].population == 95000
    assert ledger["f"]["treasury_spent"] == 15000
    assert ledger["f"]["food_spent"] == 5000


def test_shared_conscription_never_exceeds_population_cap():
    _, ws = _recruit_controller()
    faction = ws.factions["f"]
    faction.morale_actual = faction.economy_actual = 100
    faction.population = 100000
    assert conscript_with_resources(faction, 10000, 5000, 3) == 5000
    assert faction.population == 100000
    assert faction.treasury == 85000
    assert faction.food == 95000


@pytest.mark.parametrize("treasury,food,expected_strength", [(0, 10000, 0), (10000, 0, 0)])
def test_insufficient_resources_prevent_recruitment_without_accounting_leak(treasury, food, expected_strength):
    controller, ws = _recruit_controller()
    faction = ws.factions["f"]
    faction.treasury, faction.food = treasury, food
    before = (faction.treasury, faction.food, faction.strength_actual, ws.territories["t"].population)
    command = Command(faction_id="f", type="recruit", params={"territory": "t", "amount": 1000})
    outcome = controller._execute_domestic(command, ws, {})
    assert outcome["status"] == "rejected" and outcome["amount"] == 0
    assert faction.strength_actual == expected_strength
    assert (faction.treasury, faction.food, faction.strength_actual, ws.territories["t"].population) == before


def test_standalone_quarterly_tax_and_morale_apply_factors_once():
    ws = WorldState()
    ws.player_faction_id = "f"
    ws.factions["f"] = FactionState(
        id="f",
        ruler_id="r",
        name="F",
        economy_actual=100,
        population=100000,
        territories=["t"],
        morale_actual=50,
    )
    ws.territories["t"] = Territory(id="t", name="T", owner_id="f", population=100000)
    engine = QuarterlyEngine()

    def run(support, economy):
        ws.factions["f"].morale_actual = support
        ws.factions["f"].economy_actual = economy
        population = ws.factions["f"].population
        return engine.execute_quarter(ws, [], 200, 0), population

    neutral, neutral_pop = run(50, 50)
    strong, strong_pop = run(100, 100)
    assert strong.tax_revenue["f"] == pytest.approx(strong_pop * engine.params.base_tax_revenue_per_pop * 0.3 * 1.5)
    assert neutral.tax_revenue["f"] == pytest.approx(neutral_pop * engine.params.base_tax_revenue_per_pop * 0.3)
    assert strong.morale_delta["f"] > neutral.morale_delta["f"]
    assert strong.morale_delta["f"] - neutral.morale_delta["f"] <= 1


def test_receipt_reports_actual_losses_after_troop_floor():
    ws = _battle_world()
    ws.factions["attacker"].strength_actual = 100
    before = {"home": "attacker", "city": "defender"}
    delta = {"battle_results": [{"location": "city", "attacker": "attacker", "defender": "defender"}]}
    summary = StateApplier.apply_macro_delta(delta, ws)
    receipt = build_settlement_receipt(ws, 1, before, delta, applied_summary=summary)

    assert ws.factions["attacker"].strength_actual == 500
    assert receipt["battles"][0]["attacker_losses"] == 0
    assert receipt["battles"][0]["reason"] == "insufficient_power"
    assert receipt["casualties"]["troops_lost"] == receipt["battles"][0]["defender_losses"]


def test_v3_battle_override_receipt_uses_actual_army_losses():
    ws = _battle_world()
    army = Army(id="a", faction_id="attacker", location="city", units={UnitType.INFANTRY: 1000})
    ws.armies = {"a": army}
    before = {"home": "attacker", "city": "defender"}
    delta = {
        "battle_overrides": [
            {"location": "city", "attacker_id": "attacker", "casualties": {"attacker": 200, "defender": 0}}
        ]
    }
    summary = StateApplier.apply(delta, ws)
    receipt = build_settlement_receipt(ws, 1, before, delta, applied_summary=summary)
    assert summary["troops_lost"] == 200
    assert receipt["battles"][0]["attacker_losses"] == 200
    assert receipt["battles"][0]["captured"] is False


def test_synchronous_resolver_narrative_receives_frozen_receipt():
    ws = _battle_world()
    receipt = {"quarter_turn": 1, "final_owners": {"city": "defender"}}
    delta = {RECEIPT_KEY: receipt}
    captured = {}

    class FakeNarrativeEngine:
        def generate_global_narrative(self, **kwargs):
            captured.update(kwargs)
            return "A quiet quarter."

    resolver = object.__new__(QuarterlyResolver)
    resolver.narrative_engine = FakeNarrativeEngine()
    resolver._last_history_events = None
    narratives = resolver._generate_narratives(
        ws,
        {},
        {"attacker": "hold"},
        SimpleNamespace(battles=[]),
        delta,
        SimpleNamespace(id="room", scenario="three-kingdoms"),
    )
    assert narratives["global"] == "A quiet quarter."
    assert captured["settlement_receipt"] is receipt


def test_load_room_backfills_missing_current_quarter_snapshot(client):
    room_id = _start(client)
    _settle(client, room_id)
    connection.execute_write(
        "DELETE FROM game_state WHERE room_id = ? AND quarter_number = 1 AND faction_id = 'shu'",
        (room_id,),
    )
    assert models.get_game_state(room_id, 1, "shu") is None
    room = models.load_room(room_id)
    assert room is not None
    assert models.get_game_state(room_id, 1, "shu") is not None
    assert client.get(f"/api/rooms/{room_id}/status").json()["territory_owners"]


def _persist_defend_proposal(room_id):
    import json
    import uuid

    from histrategy.db.connection import execute_write
    from histrategy.server.council import state_hash
    from histrategy.server.room_manager import _get_room

    room = _get_room(room_id)
    sid = str(uuid.uuid4())
    execute_write(
        """INSERT INTO council_proposal
        (id,room_id,faction_id,quarter_number,state_hash,tier,title,decision,commands)
        VALUES (?,?,?,?,?,?,?,?,?)""",
        (sid, room_id, "shu", room.quarter_number, state_hash(room), "bottom", "固守", "固守新野",
         json.dumps([{"type": "defend", "params": {"territory": "xinye"}}])),
    )
    return sid


def test_v2_api_settlement_and_readable_narrative(client, monkeypatch):
    from histrategy.llm.narrative_context import build_global_narrative_prompt

    monkeypatch.setenv("HISTRATEGY_ENGINE", "v2")
    room_id = _start(client)
    _settle(client, room_id)
    row = models.get_quarter_turns(room_id)[0]
    delta = row["macro_delta"]
    if isinstance(delta, str):
        delta = json.loads(delta)
    receipt = delta[RECEIPT_KEY]
    assert receipt["quarter_turn"] == 1
    assert "battle_results" not in delta
    ws = models.load_room(room_id).world_state
    prompt = build_global_narrative_prompt(ws, {"shu": "固守新野"}, None, receipt)
    assert "策令（意图，不代表已执行）" not in prompt
    assert "固守新野" not in prompt
    assert "最终归属" not in prompt
    assert "本季无城池归属变更" in prompt
    assert "graph_check" not in prompt
    assert "command_id" not in prompt
    assert "final_owners" not in prompt
    assert receipt["final_owners"] == {
        tid: territory.owner_id for tid, territory in ws.territories.items()
    }
    before = prompt
    ws.factions["shu"].strength_actual += 99999
    assert build_global_narrative_prompt(ws, {"shu": "固守新野"}, None, receipt) == before
    with client.stream("GET", f"/api/rooms/{room_id}/narrative-live-stream", params={"quarter": 1}) as response:
        assert response.status_code == 200
        frames = [line[6:] for line in response.iter_lines() if line.startswith("data: ")]
    assert frames.pop() == "[DONE]"
    chronicle = "".join(json.loads(frame) for frame in frames)
    assert "最终归属" not in chronicle
    assert "本季无城池归属变更" in chronicle
    saved = models.get_quarter_turns(room_id, 1)[0]["narratives"]
    if isinstance(saved, str):
        saved = json.loads(saved)
    assert saved["global"] == chronicle


@pytest.mark.parametrize("language", ["zh", "en"])
def test_frozen_narrative_survives_serialized_season_and_live_mutation(language):
    from histrategy_engine.world import Season

    from histrategy.llm.narrative_context import build_global_narrative_prompt

    ws = _battle_world()
    ws.factions["attacker"].morale_actual = 0
    receipt = build_settlement_receipt(ws, 1, {"home": "attacker", "city": "defender"})
    decisions = {"attacker": "Defend"}
    engine = NarrativeEngine(llm_adapter=None, language=language)
    kwargs = {"year": 200, "settlement_receipt": receipt}
    before = engine.generate_global_narrative(ws, decisions, None, season=Season.SPRING, **kwargs)
    ws.factions["attacker"].strength_actual += 99999
    ws.factions["attacker"].morale_actual = 90
    streamed = "".join(engine.generate_global_narrative_stream(ws, decisions, None, season="spring", **kwargs))
    assert streamed == before
    assert "199,999" not in streamed
    assert ("民心: 90" if language == "zh" else "morale: 90") not in streamed
    enum_prompt = build_global_narrative_prompt(
        ws, decisions, None, receipt, season=Season.SPRING, is_en=language == "en"
    )
    assert enum_prompt == build_global_narrative_prompt(
        ws, decisions, None, receipt, season="spring", is_en=language == "en"
    )


@pytest.mark.parametrize("is_en", [False, True])
def test_prompt_only_includes_ownership_and_significant_resource_changes(is_en):
    from histrategy.llm.narrative_context import build_global_narrative_prompt

    ws = _battle_world()
    ws.territories["city"].owner_id = "attacker"
    receipt = build_settlement_receipt(ws, 1, {"home": "attacker", "city": "defender"})
    receipt["faction_states"]["attacker"].update(strength=120, treasury=79, food=1, morale=80, population=100)
    receipt["state_deltas"]["attacker"] = [
        {"delta_type": key, "old_value": old, "new_value": new}
        for key, old, new in [
            ("troops", 100, 120), ("treasury", 100, 79), ("food", 0, 1),
            ("morale", 80, 80), ("population", 100, 100),
        ]
    ]
    prompt = build_global_narrative_prompt(ws, {}, None, receipt, is_en=is_en)
    assert "city: defender → attacker" in prompt
    assert "home" not in prompt
    assert "100 → 79 (-21, -21.0%)" in prompt
    assert "0 → 1 (+1)" in prompt
    assert "100 → 120" not in prompt
    assert "80 → 80" not in prompt
    assert "population:" not in prompt and "人口:" not in prompt
    assert "FINAL OWNERSHIP" not in prompt and "最终归属" not in prompt
    assert "Report only recorded facts." not in prompt


def test_narrative_evidence_is_frozen_and_localized():
    from histrategy_engine.world import ClimateEvent

    from histrategy.engine.narrative_evidence import collect, snapshot
    from histrategy.llm.narrative_context import build_global_narrative_prompt

    ws = _battle_world()
    f = ws.factions["attacker"]
    f.food = 1
    f.morale_actual = 6
    before = snapshot(ws)
    owners = {"home": "attacker", "city": "defender"}
    f.food = 0
    f.morale_actual = 5
    f.tax_rate = 0.2
    f.allies.append("defender")
    f.relations["defender"] = 20
    ws.territories["home"].development = 25
    baseline = SimpleNamespace(
        command_outcomes=[{"faction": "attacker", "action": "recruit", "status": "applied",
                           "requested": 1000, "amount": 500, "treasury_delta": -1500}],
        climate_events={"home": ClimateEvent.DROUGHT, "city": ClimateEvent.NORMAL},
        resource_changes={}, character_events=[{"type": "death", "character_id": "a"}],
        diplomatic_events=[{"type": "alliance_formed", "source": "attacker", "target": "defender"}],
    )
    evidence = collect(ws, before, owners, baseline, morale_threshold=5, development_before={"home": 20},
                       prior=[{"quarter": 1, "captures": [{"territory": "city", "attacker": "defender",
                                                            "defender": "attacker"}]}])
    receipt = build_settlement_receipt(ws, 2, owners)
    receipt["narrative_evidence"] = evidence
    prompt = build_global_narrative_prompt(ws, {}, None, receipt)
    for text in ("政令执行实录", "请求 1,000", "实际 500", "粮草耗尽", "士气跌入危机阈值",
                 "外交变局", "结盟获准", "税率", "发展度", "旱灾", "前情提要"):
        assert text in prompt
    assert "death" not in prompt
    f.food = 100
    f.tax_rate = 0.6
    assert build_global_narrative_prompt(ws, {}, None, receipt) == prompt
    assert "Recorded order outcomes" in build_global_narrative_prompt(ws, {}, None, receipt, is_en=True)


def test_narrative_selects_one_major_disaster_and_neutral_risk_alerts():
    from histrategy_engine.world import ClimateEvent

    from histrategy.engine.narrative_evidence import collect, snapshot
    from histrategy.llm.narrative_context import build_global_narrative_prompt

    ws = _battle_world()
    ws.territories["hamlet"] = Territory(id="hamlet", name="Hamlet", owner_id="attacker", population=10)
    owners = {tid: t.owner_id for tid, t in ws.territories.items()}
    before = snapshot(ws)
    ws.factions["attacker"].food = 50
    ws.factions["defender"].morale_actual = 30
    baseline = SimpleNamespace(
        climate_events={"home": ClimateEvent.DROUGHT, "city": ClimateEvent.PESTILENCE,
                        "hamlet": ClimateEvent.FLOOD},
        resource_changes={"attacker": {"food_demand": 500, "economic_applied": True}},
    )
    evidence = collect(ws, before, owners, baseline)
    assert len(evidence["climate"]) == 3
    assert evidence["major_disaster"]["event"] == "pestilence"
    assert {r["kind"] for r in evidence["warnings"]} == {"low_food", "low_morale"}
    assert {r["faction"] for r in evidence["warnings"]} == {"attacker", "defender"}
    receipt = build_settlement_receipt(ws, 1, owners)
    receipt["narrative_evidence"] = evidence
    prompt = build_global_narrative_prompt(ws, {"attacker": "raw player text"}, None, receipt, is_en=True)
    assert "raw player text" not in prompt
    assert "pestilence" in prompt and "drought" not in prompt and "flood" not in prompt
    assert "falling grain reserves" in prompt and "low morale" in prompt


def test_persisted_receipt_contains_evidence_and_prior_quarter(client):
    room_id = _start(client)
    _settle(client, room_id)
    _settle(client, room_id)
    rows = models.get_quarter_turns(room_id)
    delta = rows[0]["macro_delta"]
    if isinstance(delta, str):
        delta = json.loads(delta)
    evidence = delta[RECEIPT_KEY]["narrative_evidence"]
    assert evidence["continuity"][0]["quarter"] == 1
    assert all(row["quarter"] < 2 for row in evidence["continuity"])


def test_public_support_unifies_legacy_state_and_preserves_calibrated_opening():
    from dataclasses import asdict

    from histrategy.db.models import _serialize_world_state, deserialize_world_state

    faction = FactionState(id="f", name="F", ruler_id="r", morale_actual=70, legitimacy=30, morale_baseline=70)
    assert faction.morale_actual == faction.legitimacy == 70
    assert public_support_index(faction) == 50
    faction.morale_actual = 40
    assert public_support_index(faction) == 20
    assert "legitimacy" not in asdict(faction)
    world = WorldState(factions={"f": faction})
    snapshot = _serialize_world_state(world)
    assert "legitimacy" not in snapshot["factions"]["f"]
    snapshot["factions"]["f"]["legitimacy"] = 80
    snapshot["factions"]["f"]["prestige"] = 90
    restored = deserialize_world_state(snapshot)
    assert restored.factions["f"].morale_actual == 40
    assert "prestige" not in _serialize_world_state(restored)["factions"]["f"]
    snapshot["factions"]["f"].pop("morale_actual")
    assert deserialize_world_state(snapshot).factions["f"].morale_actual == 80


def test_army_morale_changes_with_battle_independently_of_public_support():
    from histrategy_engine.map import MapEngine

    attacker = Army(id="a", faction_id="a", location="t", units={UnitType.INFANTRY: 10000}, morale=70)
    defender = Army(id="d", faction_id="d", location="t", units={UnitType.INFANTRY: 1000}, morale=70)
    world = WorldState(factions={"a": FactionState(id="a", name="a", ruler_id="a", morale_actual=40),
                                 "d": FactionState(id="d", name="d", ruler_id="d", morale_actual=80)})
    terrain = Territory(id="t", name="T", owner_id="d")
    MilitaryEngine().resolve_battle(attacker, defender, "t", MapEngine({"t": terrain}))
    assert attacker.morale == 75 and defender.morale == 62
    assert world.factions["a"].morale_actual == 40 and world.factions["d"].morale_actual == 80


def test_command_rejection_metrics_distinguish_accepted_orders_and_missing_receipts():
    from histrategy.engine.decision_bus import DecisionResult
    from histrategy.engine.settlement_receipt import summarize_command_execution

    attack = {"type": "attack", "params": {"source_territory": "wancheng", "target_territory": "xinye"}}
    policy = {"type": "enact_policy", "params": {"policy_id": "irrigation"}}
    rest = {"type": "rest", "params": {}}
    decisions = {"cao": DecisionResult("cao", "Attack", [attack, policy, rest], source="llm"),
                 "shu": DecisionResult("shu", "Rest", [rest], source="human")}
    receipt = {
        "command_outcomes": [
            {"faction": "cao", "action": "attack", "status": "rejected", "reason": "insufficient_troops"},
            {"faction": "cao", "action": "rest", "status": "applied"},
            {"faction": "shu", "action": "rest", "status": "applied"},
        ],
        "policy_events": [
            {"faction_id": "cao", "action": "enact_policy", "status": "enacted"},
            {"faction_id": "cao", "status": "production"},
        ],
    }
    metrics = summarize_command_execution(receipt, {"cao": [attack, policy, rest], "shu": [rest]}, decisions, {})
    assert metrics["by_source"]["npc"]["rejection_rate"] == 0.5
    assert metrics["by_source"]["human"]["rejection_rate"] is None
    assert metrics["by_faction"]["cao"]["rejection_reasons"] == {"insufficient_troops": 1}
    assert metrics["total"]["submitted"] == 2

    receipt["policy_events"] = []
    metrics = summarize_command_execution(receipt, {"cao": [attack, policy, rest], "shu": []}, decisions, {})
    assert metrics["total"]["missing_receipt"] == 1
    assert metrics["total"]["rejection_rate"] == 1.0

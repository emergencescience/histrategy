"""Geographic evidence must gate losses and survive into narrative receipts."""

import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from histrategy_engine.military.attack_access import check_attack_access
from histrategy_engine.military.battle_orders import compile_battle_orders
from histrategy_engine.world import Command, FactionState, Territory, WorldState

from histrategy.engine.decision_bus import DecisionResult
from histrategy.engine.macro_policy_engine import MacroPolicyEngine
from histrategy.engine.quarterly_resolver import QuarterlyResolver
from histrategy.engine.settlement_receipt import build_settlement_receipt, receipt_narrative_facts
from histrategy.engine.state_applier import StateApplier
from histrategy.llm.narrative import NarrativeEngine
from histrategy.parser.intent import IntentParser
from histrategy.policy.policy_parser import PolicyParser


def world(connected=True):
    return WorldState(
        player_faction_id="cao",
        factions={
            "cao": FactionState(
                id="cao",
                name="曹操",
                ruler_id="cao",
                strength_actual=20000,
                population=100000,
                treasury=100000,
                food=100000,
                territories=["home"],
            ),
            "shu": FactionState(
                id="shu",
                name="刘备",
                ruler_id="shu",
                strength_actual=5000,
                population=50000,
                treasury=100000,
                food=100000,
                territories=["city"],
            ),
        },
        territories={
            "home": Territory(
                id="home", name="宛城", owner_id="cao", population=100000, neighbors=["city"] if connected else []
            ),
            "city": Territory(id="city", name="新野", owner_id="shu", population=50000),
        },
    )


def proposal():
    return {
        "battle_results": [
            {
                "location": "city",
                "attacker": "cao",
                "defender": "shu",
                "territory_captured": True,
                "narrative": "INVENTED CAPTURE",
            }
        ]
    }


@pytest.mark.parametrize("relation", ["source_neighbors", "target_neighbors", "port_to_port"])
def test_access_uses_live_ownership_and_records_actual_relation(relation):
    ws = world(connected=False)
    ws.factions["cao"].territories = ["wrong_cached_city"]
    if relation == "source_neighbors":
        ws.territories["home"].neighbors = ["city"]
    elif relation == "target_neighbors":
        ws.territories["city"].neighbors = ["home"]
    else:
        ws.territories["home"].has_coast = ws.territories["city"].has_coast = True
    before = deepcopy(ws)
    access = check_attack_access(ws, "cao", "city")
    assert access.allowed and access.source == "home" and access.relation == relation
    assert ws == before
    # Losing the source invalidates access even when the faction cache claims ownership.
    ws.territories["home"].owner_id = "shu"
    ws.factions["cao"].territories = ["home"]
    assert not check_attack_access(ws, "cao", "city").allowed


@pytest.mark.parametrize("fault,reason", [("disconnected", "not_adjacent"), ("wrong_defender", "defender_not_owner")])
def test_impossible_battle_has_no_losses_or_capture(fault, reason):
    ws = world(connected=fault != "disconnected")
    delta = proposal()
    if fault == "wrong_defender":
        ws.factions["other"] = FactionState(id="other", name="其他", ruler_id="other", strength_actual=5000)
        delta["battle_results"][0]["defender"] = "other"
    before = {fid: faction.strength_actual for fid, faction in ws.factions.items()}
    # Model-supplied evidence must be replaced by the actual domain query.
    delta["battle_results"][0]["graph_check"] = {"allowed": True, "source": "invented"}
    summary = StateApplier.apply_macro_delta(delta, ws)
    battle = delta["battle_results"][0]
    assert battle["settled"]["reason"] == reason
    assert battle["territory_captured"] is False
    assert ws.territories["city"].owner_id == "shu"
    assert {fid: faction.strength_actual for fid, faction in ws.factions.items()} == before
    assert summary["troops_lost"] == summary["battles_settled"] == 0
    assert battle["graph_check"].get("source") != "invented"


@pytest.mark.parametrize("connected", [True, False])
@pytest.mark.parametrize("parser_kind", ["intent", "policy"])
@pytest.mark.parametrize("command_kind", ["object", "dict"])
def test_confirmed_command_to_graph_settlement_delta_and_narrative(monkeypatch, connected, parser_kind, command_kind):
    ws = world(connected)
    prompts = []
    macro_prompts = []

    class RecordingLLM:
        is_available = True

        def chat(self, messages, **kwargs):
            prompts.append(messages)
            return "军师根据结算回执奏报。"

        def chat_structured(self, messages, **kwargs):
            macro_prompts.append(messages)
            assert kwargs["metadata"]["category"] == "macro_sim"
            return proposal()

    llm = RecordingLLM()
    baseline = SimpleNamespace(battles=[], notable_events=[], resource_changes={})
    resolver = QuarterlyResolver(
        intent_parser=IntentParser(None) if parser_kind == "intent" else PolicyParser(None),
        turn_controller=SimpleNamespace(execute_multi_faction_turn=lambda *a, **kw: baseline),
        macro_policy_engine=MacroPolicyEngine(llm, scenario="three-kingdoms"),
        state_applier=StateApplier(),
        narrative_engine=NarrativeEngine(llm),
    )
    monkeypatch.setattr("histrategy.db.models.get_active_policies", lambda *a: [])

    params = {"target_territory": "city", "source_territory": "home", "troops": 20000}
    notes = "Confirmed council order"
    command = (
        {"faction_id": "cao", "type": "attack", "params": params, "notes": notes}
        if command_kind == "dict"
        else Command(faction_id="cao", type="attack", params=params, notes=notes)
    )
    room = SimpleNamespace(
        id="offline-graph-loop", scenario="three-kingdoms", quarter_number=0,
        active_slots=lambda: [], turn_summaries=[],
    )
    result = resolver.resolve(
        room, ws, {"cao": DecisionResult("cao", "攻新野", [command], source="human")}, llm=llm
    )
    assert len(macro_prompts) == 1
    assert f'- attack: {json.dumps(params, ensure_ascii=False)}  // {notes}' in macro_prompts[0][1]["content"]
    receipt = result.settlement_receipt
    battle = receipt["battles"][0]
    assert battle["order_check"]["command_id"] == "offline-graph-loop:1:cao:0"
    assert battle["graph_check"]["allowed"] is connected
    assert bool(receipt["captures"]) is connected
    assert receipt["final_owners"]["city"] == ("cao" if connected else "shu")
    troop_delta = next(item for item in receipt["state_deltas"]["cao"] if item["delta_type"] == "troops")
    assert troop_delta["old_value"] == 20000
    assert troop_delta["new_value"] == ws.factions["cao"].strength_actual
    assert troop_delta["delta"] == troop_delta["new_value"] - troop_delta["old_value"]
    assert troop_delta["delta"] < 0 if connected else troop_delta["delta"] == 0
    if not connected:
        assert "战斗未执行" in result.narratives["global"]
    assert prompts == []
    report = result.narratives["global"]
    assert "INVENTED CAPTURE" not in report
    assert "attack_access_v1" not in report
    significant_troops = any(
        abs(d["delta"]) > 0.2 * abs(d["old_value"])
        for changes in receipt["state_deltas"].values() for d in changes if d["delta_type"] == "troops"
    )
    assert ("兵力:" in report) == significant_troops
    if not connected:
        assert "战斗未执行" in report
    frozen = deepcopy(receipt_narrative_facts(receipt, ws))
    ws.factions["cao"].strength_actual = 1
    assert receipt_narrative_facts(receipt, ws) == frozen


def test_receipt_projection_cannot_mutate_frozen_graph_evidence():
    ws = world()
    delta = proposal()
    summary = StateApplier.apply_macro_delta(delta, ws)
    receipt = build_settlement_receipt(ws, 1, {"home": "cao", "city": "shu"}, delta, applied_summary=summary)
    facts = receipt_narrative_facts(receipt, ws)
    facts["battles"][0]["graph_check"]["source"] = "changed"
    assert receipt["battles"][0]["graph_check"]["source"] == "home"


def test_second_rejected_battle_is_not_reported_as_another_capture():
    ws = world()
    delta = proposal()
    delta["battle_results"].append(deepcopy(delta["battle_results"][0]))
    summary = StateApplier.apply_macro_delta(delta, ws)
    receipt = build_settlement_receipt(ws, 1, {"home": "cao", "city": "shu"}, delta, applied_summary=summary)
    assert len(receipt["captures"]) == 1
    assert [battle["captured"] for battle in receipt["battles"]] == [True, False]
    assert receipt["battles"][1]["reason"] == "already_owned"
    assert receipt["battles"][1]["attacker_losses"] == receipt["battles"][1]["defender_losses"] == 0
    assert summary["battles_settled"] == 1


@pytest.mark.parametrize(
    "commands",
    [
        [],
        [{"type": "rest", "params": {}}],
        [{"type": "declare_war", "params": {"target": "shu"}}],
        [{"type": "military_posture", "params": {"stance": "offensive"}}],
    ],
)
def test_model_cannot_invent_attack_without_specific_order(commands):
    ws = world()
    orders = compile_battle_orders(ws, {"cao": commands}, "room:1")
    delta = proposal()
    delta["battle_results"][0]["order_check"] = {"allowed": True, "command_id": "forged"}
    before = {fid: f.strength_actual for fid, f in ws.factions.items()}
    summary = StateApplier.apply_macro_delta(delta, ws, battle_orders=orders)
    assert summary["troops_lost"] == 0
    assert delta["battle_results"][0]["settled"]["reason"] == "no_confirmed_attack"
    assert {fid: f.strength_actual for fid, f in ws.factions.items()} == before
    assert ws.territories["city"].owner_id == "shu"


def test_order_does_not_authorize_another_city():
    ws = world()
    ws.territories["other"] = Territory(id="other", name="另一城", owner_id="shu", neighbors=["home"])
    orders = compile_battle_orders(ws, {"cao": [{"type": "attack", "params": {"target_territory": "city"}}]}, "room:1")
    delta = proposal()
    delta["battle_results"][0]["location"] = "other"
    summary = StateApplier.apply_macro_delta(delta, ws, battle_orders=orders)
    assert summary["battles_settled"] == 0
    assert ws.territories["other"].owner_id == "shu"


def test_baseline_combat_cannot_be_settled_again_by_macro_model():
    ws = world()
    orders = compile_battle_orders(ws, {"cao": [{"type": "attack", "params": {"target_territory": "city"}}]}, "room:1")
    baseline = SimpleNamespace(battles=[SimpleNamespace(attacker_id="cao", location="city")])
    delta = proposal()
    summary = StateApplier.apply_macro_delta(delta, ws, baseline, battle_orders=orders)
    assert summary["battles_settled"] == summary["troops_lost"] == 0
    assert delta["battle_results"][0]["settled"]["reason"] == "attack_already_settled"


def test_bound_source_must_still_be_owned_at_execution():
    ws = world()
    orders = compile_battle_orders(
        ws, {"cao": [{"type": "attack", "params": {"target_territory": "city", "source_territory": "home"}}]}, "room:1"
    )
    ws.territories["alternate"] = Territory(id="alternate", name="另一出发城", owner_id="cao", neighbors=["city"])
    ws.territories["home"].owner_id = "shu"
    delta = proposal()
    summary = StateApplier.apply_macro_delta(delta, ws, battle_orders=orders)
    assert summary["battles_settled"] == 0
    assert delta["battle_results"][0]["settled"]["reason"] == "invalid_source"


def test_duplicate_macro_battle_consumes_order_only_once():
    ws = world()
    orders = compile_battle_orders(ws, {"cao": [{"type": "attack", "params": {"target_territory": "city"}}]}, "room:1")
    delta = proposal()
    delta["battle_results"].append(deepcopy(delta["battle_results"][0]))
    summary = StateApplier.apply_macro_delta(delta, ws, battle_orders=orders)
    assert summary["battles_settled"] == 1
    assert delta["battle_results"][1]["settled"]["reason"] == "attack_already_settled"


def test_npc_order_authorizes_attack_while_player_only_defends():
    ws = world()
    orders = compile_battle_orders(
        ws,
        {
            "cao": [{"type": "defend", "params": {"territory": "home"}}],
            "shu": [{"type": "attack", "params": {"target_territory": "home"}}],
        },
        "room:1",
    )
    delta = {"battle_results": [{"location": "home", "attacker": "shu", "defender": "cao"}]}
    summary = StateApplier.apply_macro_delta(delta, ws, battle_orders=orders)
    assert summary["battles_settled"] == 1
    assert delta["battle_results"][0]["order_check"]["attacker"] == "shu"

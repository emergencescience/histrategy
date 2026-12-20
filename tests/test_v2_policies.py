"""Policies must travel from model recommendations to deterministic v2 receipts."""

import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from histrategy_engine.policies import POLICY_CATALOG, policy_context, prepare_policies
from histrategy_engine.world import Command, FactionState, Territory, WorldState
from jsonschema import ValidationError, validate

from histrategy.db import connection, models
from histrategy.engine.decision_bus import DecisionResult
from histrategy.engine.quarterly_resolver import QuarterlyResolver
from histrategy.engine.services import EngineServices
from histrategy.engine.settlement_receipt import build_settlement_receipt, render_receipt_section
from histrategy.llm.npc_decision_engine import NPCDecisionEngine, _npc_response_format
from histrategy.parser.intent import IntentParser, _intent_orders_schema
from histrategy.parser.territory_catalog import load_territory_catalog
from histrategy.server.council import generate_proposals, load_proposal


def world():
    ws = WorldState(
        player_faction_id="cao",
        factions={fid: FactionState(id=fid, name=fid, ruler_id=fid, treasury=10000, food=10000,
                                   strength_actual=0, territories=[tid])
                  for fid, tid in (("cao", "xuchang"), ("shu", "xinye"))},
        territories={tid: Territory(id=tid, name=tid, owner_id=fid, population=100000)
                     for fid, tid in (("cao", "xuchang"), ("shu", "xinye"))},
    )
    ws.scenario = "three-kingdoms"
    return ws


def action(pid, fid="cao", kind="enact_policy"):
    return {"type": kind, "params": {"policy_id": pid}, "faction_id": fid}


@pytest.fixture
def database(tmp_path, monkeypatch):
    monkeypatch.setattr(connection, "DATABASE_URL", f"sqlite:///{tmp_path / 'policy.db'}")
    monkeypatch.setattr(connection, "_IS_SQLITE", True)
    monkeypatch.setattr(connection, "_SCHEMA_LOADED", False)
    monkeypatch.setattr(models, "_IS_SQLITE", True)
    connection.init_db()
    connection.execute_write("INSERT INTO game_room (id) VALUES ('policy-room')")


@pytest.fixture
def controller(monkeypatch):
    monkeypatch.setenv("HISTRATEGY_ENGINE", "v2")
    return EngineServices(None).turn_controller


def test_advisor_selection_and_npc_decision_settle_in_v2(database, controller, monkeypatch):
    monkeypatch.setenv("HISTRATEGY_NPC_FORECAST_HORIZON", "1")
    ws = world()
    room = SimpleNamespace(id="policy-room", scenario=ws.scenario, quarter_number=0,
                           world_state=ws, active_slots=lambda: [], turn_summaries=[])
    data = {"analysis_markdown": "Improve food production.", "plans": [
        {"tier": "top", "title": "Irrigation", "decision": "Enact irrigation.",
         "commands": [{"type": "enact_policy", "params": {"policy_id": "irrigation"}}]},
        {"tier": "bottom", "title": "Wait", "decision": "Wait.",
         "commands": [{"type": "rest", "params": {}}]},
    ]}
    calls = []

    def chat_stream(messages, **kwargs):
        calls.append(messages)
        validate(data, kwargs["response_format"]["json_schema"]["schema"])
        return iter([json.dumps(data)])

    advisor = SimpleNamespace(_language="en", _system_prompt="Advise", _build_context=lambda *args: "State",
                              _llm=SimpleNamespace(chat_stream=chat_stream))
    frames = list(generate_proposals(advisor, room, "cao", {}, {}, "Improve food", ""))
    assert "irrigation" in calls[0][1]["content"]
    assert ws.factions["cao"].policies == {}  # Advice is not enactment.
    sid = frames[-1]["strategies"][0]["suggestion_id"]
    text, commands = load_proposal(sid, room, "cao")

    npc_calls = []

    def chat_structured(messages, **kwargs):
        npc_calls.append(messages)
        marker = "One-quarter V2 forecast (conditional estimates computed by the engine):\n"
        forecast = json.loads(messages[1]["content"].split(marker)[1])
        candidate = next(c for c in forecast["candidates"] if c["eligible"] and
                         any(o["params"].get("policy_id") == "tax_relief" for o in c["orders"]))
        response = {"decision": "Ease taxes.", "candidate_id": candidate["id"]}
        validate(response, kwargs["response_format"]["json_schema"]["schema"])
        return response

    npc = NPCDecisionEngine(SimpleNamespace(is_available=True, chat_structured=chat_structured))
    npc_text, npc_commands = npc.generate(ws, "shu")
    assert "tax_relief" in npc_calls[0][1]["content"]
    assert not ws.factions["shu"].policies
    resolver = QuarterlyResolver(intent_parser=IntentParser(None), turn_controller=controller)
    # No macro engine or macro LLM is involved.
    result = resolver.resolve(room, ws, {
        "cao": DecisionResult("cao", text, commands, source="human"),
        "shu": DecisionResult("shu", npc_text, npc_commands, source="ai"),
    }, llm=None)
    events = result.baseline.policy_events
    assert {e["faction_id"] for e in events if e["status"] == "enacted"} == {"cao", "shu"}
    assert any(e["status"] == "production" and e["food_delta"] > 0 for e in events)
    assert result.settlement_receipt["policy_events"] == events
    assert ws.factions["cao"].policies["irrigation"]["status"] == "active"
    assert "Irrigation program" in render_receipt_section(result.settlement_receipt, ws, is_en=True)


def test_food_bonus_changes_production_not_stock_and_cost_is_paid_once(controller):
    ws, control = world(), world()
    original = deepcopy(ws)
    result = controller.execute_turn(ws, [action("irrigation")], year=207, turn_number=1)
    baseline = controller.execute_turn(control, [], year=207, turn_number=1)
    production = sum(e.get("food_delta", 0) for e in result.policy_events if e["status"] == "production")
    assert production > 0
    assert ws.factions["cao"].food - control.factions["cao"].food == production
    assert ws.factions["cao"].treasury - control.factions["cao"].treasury == -800
    assert baseline.policy_events == []
    # Reload through both supported serialization routes.
    serialized = models._serialize_world_state(ws)
    reloaded = models.deserialize_world_state(serialized)
    assert reloaded.factions["cao"].policies == ws.factions["cao"].policies
    legacy = world()
    legacy.from_dict(ws.to_dict())
    assert legacy.factions["cao"].policies == ws.factions["cao"].policies
    result2 = controller.execute_turn(reloaded, [], year=207, turn_number=2)
    controller.execute_turn(control, [], year=207, turn_number=2)
    assert not any(e["status"] == "enacted" for e in result2.policy_events)
    assert reloaded.factions["cao"].treasury - control.factions["cao"].treasury == -800
    assert original.factions["cao"].food == 10000


def test_ordered_repeal_conflicts_cumulative_cost_and_no_mutation():
    ws = world()
    prepare_policies(ws, [Command(**action("tax_relief"))], 1)
    parser = IntentParser(None)
    commands = [action("tax_relief", kind="repeal_policy"), action("trade_monopoly")]
    assert len(parser.revalidate(commands, "cao", ws)) == 2
    assert ws.factions["cao"].policies["tax_relief"]["status"] == "active"
    events = prepare_policies(ws, [Command(**c) for c in commands], 2)
    assert [e["status"] for e in events] == ["revoked", "enacted"]
    assert prepare_policies(ws, [Command(**action("tax_relief"))], 2)[0]["reason"] == "conflicting_policy_repeal_first"
    ws = world()
    ws.factions["cao"].treasury = 900
    checked = parser.revalidate([action("irrigation"), action("agricultural_settlement")], "cao", ws)
    assert len(checked) == 1
    assert "insufficient_treasury" in parser._validation_warnings[0]
    assert ws.factions["cao"].treasury == 900


def test_repeal_and_expiry_remove_recurring_effects(controller):
    ws = world()
    result = controller.execute_turn(ws, [action("emergency_taxation")], turn_number=1)
    assert any(e["status"] == "production" and e["treasury_delta"] > 0 for e in result.policy_events)
    assert any(e["status"] == "applied" for e in controller.execute_turn(ws, [], turn_number=2).policy_events)
    result = controller.execute_turn(ws, [], turn_number=3)
    assert result.policy_events == [{"faction_id": "cao", "policy_id": "emergency_taxation", "status": "expired"}]
    controller.execute_turn(ws, [action("irrigation")], turn_number=4)
    result = controller.execute_turn(ws, [action("irrigation", kind="repeal_policy")], turn_number=5)
    assert not any(e["status"] in {"production", "applied"} for e in result.policy_events)


@pytest.mark.parametrize("pid,reason", [("invented", "unknown_policy"), ("irrigation", "insufficient_treasury")])
def test_invalid_policy_cannot_change_state(pid, reason):
    ws = world()
    ws.factions["cao"].treasury = 0
    before = deepcopy(ws)
    events = prepare_policies(ws, [Command(**action(pid))], 1)
    assert events[0]["reason"] == reason
    assert ws == before


def test_inactive_and_scenery_factions_cannot_enact():
    ws = world()
    ws.settled_faction_ids = ["cao"]
    assert prepare_policies(ws, [Command(**action("tax_relief", "shu"))], 1)[0]["reason"] == "faction_not_settled"
    ws.factions["cao"].is_active = False
    assert prepare_policies(ws, [Command(**action("tax_relief"))], 1)[0]["reason"] == "faction_not_settled"


def test_policy_schema_rejects_invented_ids_and_model_coefficients():
    ws = world()
    schema = _intent_orders_schema(load_territory_catalog(ws.scenario, ws))
    for command in ({"type": "enact_policy", "params": {"policy_id": "imaginary"}},
                    {"type": "enact_policy", "params": {"policy_id": "irrigation", "food_multiplier": 99}}):
        with pytest.raises(ValidationError):
            validate({"commands": [command]}, schema)
        with pytest.raises(ValidationError):
            validate({"decision": "Invent", "commands": [command]}, _npc_response_format()["json_schema"]["schema"])
    assert all(pid in policy_context(ws, "cao") for pid in POLICY_CATALOG)


def test_db_projection_does_not_resurrect_repealed_or_expired_policies(database):
    with connection.transaction():
        for status in ("active", "revoked", "active", "expired"):
            models.save_policy_state("policy-room", 1, "cao", "catalog", "irrigation", status=status)
            assert len(models.get_active_policies("policy-room", "cao")) == (status == "active")
    # Nested writes must remain part of the outer settlement transaction.
    with pytest.raises(RuntimeError), connection.transaction():
        models.save_policy_state("policy-room", 2, "cao", "catalog", "irrigation")
        raise RuntimeError("Abort settlement")
    assert not models.get_active_policies("policy-room", "cao")
    models.save_policy_state("policy-room", 1, "cao", "catalog", "irrigation")
    models.advance_policies("policy-room", 20)
    assert models.get_active_policies("policy-room", "cao")


def test_receipt_records_rejected_policy(controller):
    ws = world()
    result = controller.execute_turn(ws, [action("invented")])
    receipt = build_settlement_receipt(ws, 1, {tid: t.owner_id for tid, t in ws.territories.items()}, baseline=result)
    assert receipt["policy_events"][0]["reason"] == "unknown_policy"


def test_policy_commands_are_bound_to_submitting_faction():
    ws = world()
    forged = action("tax_relief", fid="shu")
    checked = IntentParser(None).revalidate([forged], "cao", ws)
    assert checked[0]["faction_id"] == "cao"
    assert forged["faction_id"] == "shu"
    prepare_policies(ws, [Command(**checked[0])], 1)
    assert ws.factions["cao"].policies["tax_relief"]["status"] == "active"
    assert not ws.factions["shu"].policies

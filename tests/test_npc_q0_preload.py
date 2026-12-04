"""Regression tests for repository-backed NPC Q0 decisions."""

import pytest

from histrategy.engine.decision_bus import DecisionResult
from histrategy.engine.faction_slot import create_ai_slot, create_human_slot
from histrategy.engine.game_room import GameRoom, RoomPhase
from histrategy.server import room_manager


@pytest.mark.parametrize("scenario", ["nanming", "rome-triumvirate", "three-kingdoms"])
def test_all_scenarios_have_bilingual_q0_decisions(scenario):
    data = room_manager._load_repo_npc_decisions(scenario)

    assert data is not None
    assert data["decisions"]
    for faction_data in data["decisions"].values():
        assert {"zh", "en"} <= set(faction_data)
        for decision in faction_data.values():
            assert decision["decision_text"]


def _three_kingdoms_room(quarter_number=0):
    room = GameRoom(
        id="q0-preload-test",
        scenario="three-kingdoms",
        quarter_number=quarter_number,
        phase=RoomPhase.WAITING,
        world_state=object(),
        metadata={"lang": "zh"},
        slots={
            "cao": create_human_slot("cao", "player"),
            "shu": create_ai_slot("shu"),
            "wu": create_ai_slot("wu"),
        },
    )
    room.major_npc_ids = {"shu", "wu"}
    return room


def test_q0_preload_skips_llm(monkeypatch):
    room = _three_kingdoms_room()
    llm = object()
    called = False

    monkeypatch.setattr(room_manager, "_get_llm", lambda: llm)
    monkeypatch.setattr(room_manager, "_persist_npc_decisions", lambda *_: None)

    def fail_if_called(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("Q0 preloaded decisions must not call the LLM")

    monkeypatch.setattr("histrategy.engine.decision_bus.collect_all_decisions", fail_if_called)

    room_manager._trigger_npc_decisions(room)

    assert not called
    assert room.slots["shu"].has_submitted()
    assert room.slots["wu"].has_submitted()
    assert not room.slots["cao"].has_submitted()


def test_q1_does_not_read_repo_preload(monkeypatch):
    room = _three_kingdoms_room(quarter_number=1)
    collect_called = False

    def fail_if_loaded(*_args, **_kwargs):
        raise AssertionError("Q1 must not read the Q0 repository file")

    def collect(*_args, **_kwargs):
        nonlocal collect_called
        collect_called = True
        return {
            "shu": DecisionResult("shu", "Q1 Shu decision", source="test"),
            "wu": DecisionResult("wu", "Q1 Wu decision", source="test"),
        }

    monkeypatch.setattr(room_manager, "_load_repo_npc_decisions", fail_if_loaded)
    monkeypatch.setattr(room_manager, "_get_llm", lambda: object())
    monkeypatch.setattr(room_manager, "_persist_npc_decisions", lambda *_: None)
    monkeypatch.setattr("histrategy.engine.decision_bus.collect_all_decisions", collect)

    room_manager._trigger_npc_decisions(room)

    assert collect_called
    assert room.slots["shu"].pending_decision == "Q1 Shu decision"
    assert room.slots["wu"].pending_decision == "Q1 Wu decision"

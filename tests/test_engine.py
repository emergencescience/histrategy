"""Tests for the local engine's deterministic intro and turn paths."""

import pytest

from histrategy.engine.game import GameEngine


@pytest.fixture(autouse=True)
def isolated_save_dir(tmp_path, monkeypatch):
    """Keep tests away from the user's real ~/.histrategy save directory."""
    monkeypatch.setenv("HISTRATEGY_DATA_DIR", str(tmp_path / ".histrategy"))
    yield


class TestOfflineResponses:
    """Check the response shape without an LLM."""

    def test_fallback_plan_data_schema(self):
        """Engine fallback plan data must conform to the new schema (court_dialogue, not advisors)."""
        engine = GameEngine(new_game=True)
        engine.set_player_faction("cao")
        plan = engine.get_plan_data()
        assert "court_dialogue" in plan
        assert "suggestions" in plan
        assert "season_summary" in plan
        assert "advisors" not in plan
        assert len(plan["court_dialogue"]) > 10
        assert len(plan["suggestions"]) >= 3

    def test_fallback_intro_data_schema(self):
        """Engine fallback intro data must return narrative, npc_actions, and new_choices."""
        engine = GameEngine(new_game=True)
        engine.set_player_faction("cao")
        intro = engine.get_intro_scene()
        assert "narrative" in intro
        assert "npc_actions" in intro
        assert "new_choices" in intro
        assert len(intro["new_choices"]) == 4


def test_local_turn_advances_without_an_llm():
    engine = GameEngine(new_game=True)
    engine.set_player_faction("shu")
    before = engine.world_state_v2.turn_number

    result = engine.process_turn("整顿内政")

    assert engine.world_state_v2.turn_number == before + 1
    assert result["narrative"]

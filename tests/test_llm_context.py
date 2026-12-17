"""Neutral global narrative evidence excludes personal events and raw player intent."""

from histrategy_engine.world import WorldState

from histrategy.llm.narrative_context import build_global_narrative_prompt


def test_global_narrative_omits_character_changes():
    receipt = {"narrative_evidence": {"characters": [
        {"type": "defection", "character_id": "xunyu", "new_faction": "shu"},
    ]}}
    report = build_global_narrative_prompt(WorldState(), {"shu": "private intent"}, None, receipt)
    assert "人物变易" not in report
    assert "xunyu" not in report
    assert "private intent" not in report

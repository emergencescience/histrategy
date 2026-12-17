"""
Global narrative evidence excludes raw player intent and command notes.
"""

import pytest
from histrategy_engine import (
    Command,
    Season,
    TurnResult,
)

# ═══════════════════════════════════════════════════════════════
# Fixtures
# ═══════════════════════════════════════════════════════════════


@pytest.fixture
def sample_turn_result_with_context():
    """TurnResult with player decision and commands.

    字段名 2026-10-04 由 player_commands 改为 parsed_commands（用户裁定）：
    房间路径把**所有势力**的命令合并后传进 execute_turn，所以这个字段装的是
    全体该回合的解析后命令。`player_commands` 仍保留为只读别名，但构造时
    必须用 parsed_commands。
    """
    return TurnResult(
        year=208,
        season=Season.SPRING,
        turn_number=3,
        player_decision="【南征刘备】集结宛城5万步兵和1万骑兵，春季行军进攻新野。在下邳部署防守。",
        parsed_commands=[
            Command(
                type="attack",
                params={"target_territory": "xinye"},
                faction_id="cao",
                notes="【南征刘备战役】主力行动：从宛城集结6万大军进攻新野",
            ),
            Command(
                type="defend",
                params={"territory": "xiapi"},
                faction_id="cao",
                notes="【南征刘备战役】东线防御：防范孙权从庐江进攻",
            ),
        ],
    )


def test_narrative_context_uses_settlement_not_player_intents(sample_turn_result_with_context):
    from histrategy_engine.world import WorldState

    from histrategy.llm.narrative_context import build_global_narrative_prompt

    world = WorldState(year=208, season=Season.SPRING)
    result = sample_turn_result_with_context
    report = build_global_narrative_prompt(world, {"cao": result.player_decision}, result, None)
    assert "208年春" in report
    assert "南征刘备" not in report
    assert "防范孙权" not in report
    assert "解析后的军令" not in report

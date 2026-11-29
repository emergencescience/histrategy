"""Ensure the active intro path describes the selected faction."""
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from histrategy.engine.game import GameEngine  # noqa: E402

# 世界里持有领地的势力（见 scenarios/three-kingdoms/knowledge/initial_state.json）。
# 其中只有 cao/shu/wu 可玩、参与 AI 决策；liubiao/liuzhang 仅据地（见文件末尾的模型说明）。
WORLD_FACTIONS = {
    "cao": "曹操",
    "shu": "刘备",
    "wu": "孙权",
    "liubiao": "刘表",
    "liuzhang": "刘璋",
}


def _intro_line(fid: str) -> str:
    """跑一次开局，取出开场白里「你，…」那一行。"""
    e = GameEngine(new_game=True)
    e.set_player_faction(fid)
    nar = (e.get_intro_scene() or {}).get("narrative", "") or ""
    lines = [ln for ln in nar.split("\n") if ln.startswith("你，")]
    assert lines, f"{fid}: 开场白里没有「你，…」这一行（identity 缺失）"
    return lines[0]


@pytest.mark.parametrize("fid,want", sorted(WORLD_FACTIONS.items()))
def test_intro_names_the_actual_player_faction(fid, want, tmp_path, monkeypatch):
    monkeypatch.setenv("HISTRATEGY_DATA_DIR", str(tmp_path))
    line = _intro_line(fid)
    assert want in line, f"{fid}: 开场白没提到正确的主公 {want}: {line}"


@pytest.mark.parametrize("fid", [f for f in WORLD_FACTIONS if f != "cao"])
def test_non_cao_faction_never_poses_as_cao(fid, tmp_path, monkeypatch):
    """非曹操势力绝不能被自我介绍成曹操 —— 这正是当初那条 bug。"""
    monkeypatch.setenv("HISTRATEGY_DATA_DIR", str(tmp_path))
    line = _intro_line(fid)
    assert "曹操" not in line, f"{fid}: 又被冒充成曹操了: {line}"


def test_unregistered_faction_falls_back_without_impersonating(tmp_path, monkeypatch):
    """世界里没有的势力（如 zhanglu）走兜底，也**不得**冒充任何既有主公。"""
    monkeypatch.setenv("HISTRATEGY_DATA_DIR", str(tmp_path))
    e = GameEngine(new_game=True)
    e.set_player_faction("zhanglu")  # 不在 three-kingdoms 世界里
    nar = (e.get_intro_scene() or {}).get("narrative", "") or ""
    assert nar.strip(), "兜底开场白不该是空的"
    assert "你，曹操" not in nar, f"兜底把玩家冒充成曹操: {nar[:120]}"


# ─────────────────────────────────────────────────────────────
# 势力分层的**事实模型**（founder 2026-10-03 明确）：
#   三国剧本只有 3 股需要 npc_decision 的势力：魏 / 蜀 / 吴（也是仅有的可玩势力）。
#   刘表、刘璋只是**据地势力**：地图上持有领地，但既不可选、也不参与 AI 决策。
# 下面把这条模型钉住 —— 免得有人（包括我）再为不可选势力写专属内容，或反过来
# 让不该决策的势力拿到决策。
# ─────────────────────────────────────────────────────────────
from histrategy.engine.faction_slot import (  # noqa: E402
    LLM_NPC_FACTIONS,
    PLAYABLE_FACTIONS,
)
from histrategy.engine.suggestions import build_suggestions  # noqa: E402

INERT = ("liubiao", "liuzhang")


def test_three_kingdoms_has_exactly_three_decision_factions():
    """三国只有魏蜀吴需要 npc_decision，也只有这三家可玩。"""
    assert PLAYABLE_FACTIONS == ["cao", "shu", "wu"], PLAYABLE_FACTIONS
    assert LLM_NPC_FACTIONS == {"cao", "shu", "wu"}, LLM_NPC_FACTIONS


def test_territory_holders_are_not_decision_factions():
    """刘表/刘璋在世界里持有领地，但**不在**可玩/决策集合里（founder 的模型）。"""
    for fid in INERT:
        assert fid not in PLAYABLE_FACTIONS, f"{fid} 不该可玩"
        assert fid not in LLM_NPC_FACTIONS, f"{fid} 不该参与 AI 决策"


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_opening_suggestions_use_current_resources(lang):
    from types import SimpleNamespace

    faction = SimpleNamespace(food=0, treasury=10_000, morale_actual=60, strength_actual=12_000,
                              territories=["xinye", "jiangxia"])
    world = SimpleNamespace(factions={"shu": faction})
    expected = "粮草不足" if lang == "zh" else "Low food"

    suggestions = build_suggestions(world, "shu", lang, limit=4)

    assert len(suggestions) == 4
    assert suggestions[0].startswith(expected)
    assert all("曹操" not in suggestion and "Cao Cao" not in suggestion for suggestion in suggestions)

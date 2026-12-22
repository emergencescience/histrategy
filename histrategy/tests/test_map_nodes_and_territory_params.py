"""Map-node completeness + territory-param normalisation.

Two defects this file guards, both of which presented to players as "the
advisor says I can march there, the engine says no such city":

1. ``territories.json`` was missing cities that the frontend map draws and the
   NPC prompt names (合肥 / 寿春 / 樊城 / 桂阳 / 零陵 / 武陵). Commands aimed at
   them were silently dropped.
2. The LLM sometimes packed several places into one param
   (``source_territory='chaisang, danyang'``). The engine wants a single id, so
   the command either vanished or executed with no source and no error.
"""

import json
from pathlib import Path

import pytest
from histrategy_engine.world import Command

from histrategy.engine.faction_slot import TERRITORY_NAME_MAP
from histrategy.parser.intent import normalize_territory_params

REPO = Path(__file__).resolve().parents[2]
SCEN = REPO / "scenarios" / "three-kingdoms" / "knowledge"
NEW_NODES = {
    "fancheng": ("樊城", "liubiao"),
    "shouchun": ("寿春", "cao"),
    "hefei": ("合肥", "cao"),
    "guiyang": ("桂阳", "liubiao"),
    "lingling": ("零陵", "liubiao"),
    "wuling": ("武陵", "liubiao"),
}


@pytest.fixture(scope="module")
def territories():
    return json.loads((SCEN / "territories.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def initial_state():
    return json.loads((SCEN / "initial_state.json").read_text(encoding="utf-8"))


# ── 1. map integrity ────────────────────────────────────────────────────────


def test_new_nodes_present_with_owner(territories):
    by_id = {t["id"]: t for t in territories}
    for tid, (name, owner) in NEW_NODES.items():
        assert tid in by_id, f"{tid} missing from territories.json"
        assert by_id[tid]["name"] == name
        assert by_id[tid]["owner_id"] == owner, f"{tid} owner drifted"


def test_every_neighbor_exists(territories):
    ids = {t["id"] for t in territories}
    dangling = {(t["id"], n) for t in territories for n in t.get("neighbors", []) if n not in ids}
    assert not dangling, f"neighbors pointing at non-existent territories: {sorted(dangling)}"


def test_adjacency_is_symmetric(territories):
    """A one-way edge makes an attack look non-adjacent from one side only."""
    edges = {(t["id"], n) for t in territories for n in t.get("neighbors", [])}
    one_way = {(a, b) for (a, b) in edges if (b, a) not in edges}
    assert not one_way, f"one-directional adjacency: {sorted(one_way)}"


def test_initial_state_lists_new_nodes(initial_state):
    factions = initial_state["factions"]
    cao = set(factions["cao"]["territories"])
    liubiao = set(factions["liubiao"]["territories"])
    assert {"shouchun", "hefei", "chenliu", "jinyang"} <= cao
    assert {"guiyang", "lingling", "wuling", "fancheng", "xiling"} <= liubiao
    assert "jiangxia" in factions["shu"]["territories"]


def test_initial_state_territories_all_exist(territories):
    ids = {t["id"] for t in territories}
    for fid, f in json.loads((SCEN / "initial_state.json").read_text(encoding="utf-8"))["factions"].items():
        unknown = set(f.get("territories", [])) - ids
        assert not unknown, f"faction {fid} lists unknown territories: {sorted(unknown)}"


# ── 2. aliases: 寿春 = 九江 = 淮南 ───────────────────────────────────────────


@pytest.mark.parametrize(
    "alias,expected",
    [
        ("寿春", "shouchun"),
        ("寿阳", "shouchun"),
        ("jiujiang", "shouchun"),
        ("合肥", "hefei"),
        ("合淝", "hefei"),
        ("庐州", "hefei"),
        ("樊城", "fancheng"),
        ("桂阳", "guiyang"),
        ("零陵", "lingling"),
        ("武陵", "wuling"),
    ],
)
def test_alias_resolves_to_single_node(alias, expected):
    assert TERRITORY_NAME_MAP.get(alias) == expected


# ── 3. multi-valued params ──────────────────────────────────────────────────


def _attack(**params):
    return Command(type="attack", params=params, faction_id="wu")


def test_comma_string_collapses_to_first_place():
    cmds = [_attack(target_territory="hefei", source_territory="chaisang, danyang")]
    assert normalize_territory_params(cmds, {"hefei", "chaisang", "danyang"}) == 1
    assert cmds[0].params["source_territory"] == "chaisang"
    assert cmds[0].params["target_territory"] == "hefei"


def test_chinese_separators_and_names_collapse():
    cmds = [_attack(target_territory="合肥", source_territory="柴桑、丹阳")]
    normalize_territory_params(cmds, {"hefei", "chaisang", "danyang"})
    assert cmds[0].params["target_territory"] == "hefei"
    assert cmds[0].params["source_territory"] == "chaisang"


def test_unresolvable_multi_value_is_left_alone_for_the_validator():
    cmds = [_attack(target_territory="atlantis, eldorado")]
    normalize_territory_params(cmds, {"hefei"})
    assert cmds[0].params["target_territory"] == "atlantis, eldorado"


def test_single_name_is_canonicalised():
    cmds = [_attack(target_territory="寿春")]
    normalize_territory_params(cmds, {"shouchun"})
    assert cmds[0].params["target_territory"] == "shouchun"


def test_move_destination_is_covered():
    cmd = Command(type="move", params={"destination": "武陵, 零陵"}, faction_id="shu")
    normalize_territory_params([cmd], {"wuling", "lingling"})
    assert cmd.params["destination"] == "wuling"


# ── 4. loader end-to-end ────────────────────────────────────────────────────


def test_loader_gives_cao_the_eastern_anchor():
    from histrategy.engine.scenario_loader import ScenarioLoader

    ws = ScenarioLoader("three-kingdoms").build_world_state("shu")
    for tid in ("hefei", "shouchun", "chenliu", "jinyang"):
        assert tid in ws.territories, f"{tid} not in world state"
        assert ws.territories[tid].owner_id == "cao"
    assert {"hefei", "shouchun", "chenliu", "jinyang"} <= set(ws.factions["cao"].territories)
    for tid in ("guiyang", "lingling", "wuling", "fancheng", "xiling"):
        assert ws.territories[tid].owner_id == "liubiao"
    assert ws.territories["jiangxia"].owner_id == "shu"


# ── 5. keyword fallback: name boundaries + target position ─────────────────


def _parser():
    from histrategy.parser.intent import IntentParser

    return IntentParser(llm_adapter=None, scenario="three-kingdoms")


def test_ascii_id_does_not_match_inside_another_id():
    """『庐江(lujiang)』 must not read as containing 蓟(ji)."""
    from histrategy.parser.intent import name_in_text

    assert name_in_text("ji", "自庐江(lujiang)出兵") is False
    assert name_in_text("ji", "攻蓟(ji)") is True
    assert name_in_text("ye", "新野(xinye)") is False
    assert name_in_text("ye", "邺城(ye)") is True


def test_attack_targets_the_place_after_the_verb():
    """『自庐江出兵两万，攻寿春』 is one attack, at 寿春 — not at 庐江."""
    cmds = _parser().parse("自庐江出兵两万，攻寿春", "wu")
    attacks = [c for c in cmds if c.type == "attack"]
    assert attacks, cmds
    assert attacks[0].params["target_territory"] == "shouchun"


def test_staging_clause_alone_does_not_fire_an_attack():
    cmds = _parser().parse("自庐江出兵两万", "wu")
    assert [c for c in cmds if c.type == "attack"] == []


def test_source_territory_from_single_sentence():
    cmds = _parser().parse("由江陵攻武陵", "wu")
    attacks = [c for c in cmds if c.type == "attack"]
    assert attacks and attacks[0].params["target_territory"] == "wuling"
    assert attacks[0].params.get("source_territory") != ""

"""Coverage and layout guards for the canonical Three Kingdoms knowledge base."""

from __future__ import annotations

import json
from pathlib import Path

from histrategy.engine.faction_slot import TERRITORY_NAME_MAP
from histrategy.parser.territory_catalog import (
    load_territory_catalog,
    normalize_place_name,
    territory_value_schema,
)

REPO = Path(__file__).resolve().parents[1]
SCENARIO = REPO / "scenarios" / "three-kingdoms" / "knowledge"

EXPANDED_OWNERS = {
    "changan": "cao",
    "hongnong": "cao",
    "pingyuan": "cao",
    "nanpi": "cao",
    "pengcheng": "cao",
    "runan": "cao",
    "linzi": "cao",
    "guangling": "cao",
    "xiling": "liubiao",
    "yuzhang": "wu",
    "chenliu": "cao",
    "jinyang": "cao",
    "jingkou": "wu",
    "hanshui": "zhanglu",
}


def _load(name: str):
    return json.loads((SCENARIO / name).read_text(encoding="utf-8"))


def test_expanded_map_nodes_and_initial_ownership_are_consistent():
    territories = {row["id"]: row for row in _load("territories.json")}
    initial = _load("initial_state.json")
    assert len(territories) >= 40

    for territory_id, owner in EXPANDED_OWNERS.items():
        assert territory_id in territories
        assert territories[territory_id]["owner_id"] == owner
        assert initial["territories"][territory_id]["owner"] == owner
        faction_territories = next(
            faction["territories"]
            for faction in initial["factions"].values()
            if faction["name"] == {"cao": "曹操", "wu": "孙权", "liubiao": "刘表", "zhanglu": "张鲁"}[owner]
        )
        assert territory_id in faction_territories


def test_alias_sidecar_covers_every_city_without_cross_city_collisions():
    aliases = _load("territory_aliases.json")
    territories = {row["id"] for row in _load("territories.json")}
    assert set(aliases) == territories
    assert sum(len(values) for values in aliases.values()) >= 150

    seen: dict[str, str] = {}
    for territory_id, names in aliases.items():
        for name in names:
            key = normalize_place_name(name)
            assert key not in seen or seen[key] == territory_id, name
            seen[key] = territory_id


def test_expanded_alias_resolution_is_exact_and_schema_advertised():
    catalog = load_territory_catalog(
        scenario="three-kingdoms",
        legacy_aliases=TERRITORY_NAME_MAP,
    )
    schema_values = set(territory_value_schema(catalog)["enum"])

    expected = {
        "长安": "changan",
        "长安城": "changan",
        "chang'an": "changan",
        "西安": "changan",
        "南昌": "yuzhang",
        "徐州": "pengcheng",
        "扬州": "guangling",
        "广陵": "guangling",
        "临淄": "linzi",
        "南皮": "nanpi",
        "汝南": "runan",
        "弘农": "hongnong",
    }
    for name, territory_id in expected.items():
        assert catalog.resolve(name) == territory_id
        assert normalize_place_name(name) in {normalize_place_name(value) for value in schema_values}

    # These are regions, not exact city aliases. They must fail closed rather
    # than being silently redirected to a nearby city.
    for name in ("关西", "关中", "淮南", "荆州", "益州"):
        assert catalog.resolve(name) is None


def test_nanchang_is_not_chaisang_and_changan_is_not_luoyang():
    catalog = load_territory_catalog(scenario="three-kingdoms")
    assert catalog.resolve("南昌") == "yuzhang"
    assert catalog.resolve("柴桑") == "chaisang"
    assert catalog.resolve("长安") == "changan"
    assert catalog.resolve("洛阳") == "luoyang"


def test_three_kingdoms_catalog_does_not_advertise_traditional_aliases():
    catalog = load_territory_catalog(
        scenario="three-kingdoms",
        legacy_aliases=TERRITORY_NAME_MAP,
    )
    for name in ("許都", "建業", "吳郡", "會稽", "襄陽", "長沙", "壽春", "廬州"):
        assert catalog.resolve(name) is None, name
        assert name not in catalog.accepted_values


def test_legacy_knowledge_paths_are_removed_and_canonical_events_exist():
    legacy = REPO / "histrategy-knowledge"
    assert not legacy.exists()
    assert not legacy.is_symlink()
    assert not (REPO / "histrategy" / "knowledge" / "data").exists()
    assert (SCENARIO / "events.json").is_file()

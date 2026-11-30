"""Deterministic tests for scenario aliases, schemas, and server resolution."""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import httpx
import pytest

from histrategy.engine.faction_slot import TERRITORY_NAME_MAP
from histrategy.llm.adapter import LLMAdapter
from histrategy.parser.intent import IntentParser, _intent_orders_schema, normalize_territory_params
from histrategy.parser.territory_catalog import load_territory_catalog, normalize_place_name
from histrategy.policy.policy_parser import POLICY_PARSE_SYSTEM, PolicyParser, _policy_orders_schema
from histrategy.policy.policy_types import POLICY_COMMAND_TYPES


class FakeLLM:
    is_available = True

    def __init__(self, commands):
        self.commands = commands
        self.response_format = None
        self.messages = None

    def chat_structured(self, messages, response_format=None, **kwargs):
        self.messages = messages
        self.response_format = response_format
        return {"commands": copy.deepcopy(self.commands)}


def _world(owned=("xuchang",), territory_ids=("xuchang", "shouchun")):
    return SimpleNamespace(
        territories={territory_id: SimpleNamespace(name=territory_id) for territory_id in territory_ids},
        factions={
            "cao": SimpleNamespace(territories=list(owned), allies=[], name="曹操", is_active=True),
        },
    )


def _variant(schema: dict, command_type: str) -> dict:
    variants = schema["properties"]["commands"]["items"]["anyOf"]
    return next(variant for variant in variants if variant["properties"]["type"]["enum"] == [command_type])


def _territory_enum(schema: dict, value_schema: dict) -> list[str]:
    assert value_schema["$ref"] == "#/$defs/TerritoryName"
    return schema["$defs"]["TerritoryName"]["enum"]


@pytest.mark.parametrize(
    ("alias", "expected"),
    [
        ("寿春", "shouchun"),
        ("壽春", "shouchun"),
        ("寿阳", "shouchun"),
        ("寿县", "shouchun"),
        ("九江", "shouchun"),
        ("淮南", "shouchun"),
        ("Jiujiang", "shouchun"),
        ("  SHOUCHUN  ", "shouchun"),
        ("郴州", "guiyang"),
        ("永州", "lingling"),
        ("常德", "wuling"),
    ],
)
def test_three_kingdoms_aliases_resolve_exactly(alias, expected):
    catalog = load_territory_catalog("three-kingdoms", legacy_aliases=TERRITORY_NAME_MAP)
    assert catalog.resolve(alias) == expected


def test_rome_city_aliases_come_from_scenario_data_and_do_not_leak():
    catalog = load_territory_catalog("rome-triumvirate", legacy_aliases=TERRITORY_NAME_MAP)
    assert catalog.resolve("叙拉古") == "sicilia"
    assert catalog.resolve("Syracuse") == "sicilia"
    assert catalog.resolve("锡拉库萨") == "sicilia"
    assert catalog.resolve("寿春") is None
    assert "shouchun" not in catalog.accepted_values


def test_live_map_filters_schema_to_current_scenario_ids():
    catalog = load_territory_catalog(
        "three-kingdoms",
        SimpleNamespace(territories={"shouchun": object()}),
        TERRITORY_NAME_MAP,
    )
    assert catalog.ids == ("shouchun",)
    assert catalog.resolve("九江") == "shouchun"
    assert catalog.resolve("洛阳") is None


def test_ambiguous_aliases_are_rejected_instead_of_guessed(monkeypatch):
    records = [
        {"id": "first", "name": "甲", "cities": ["同名"]},
        {"id": "second", "name": "乙", "cities": ["同名"]},
    ]
    monkeypatch.setattr(
        "histrategy.parser.territory_catalog._scenario_records",
        lambda scenario: (records, {}),
    )
    catalog = load_territory_catalog("test")
    assert catalog.resolve("同名") is None
    assert "同名" not in catalog.accepted_values
    assert normalize_place_name("同名") in catalog.ambiguous


def test_canonical_ids_cannot_be_stolen_by_another_territory_alias(monkeypatch):
    records = [
        {"id": "first", "name": "甲", "cities": ["second"]},
        {"id": "second", "name": "乙"},
    ]
    monkeypatch.setattr(
        "histrategy.parser.territory_catalog._scenario_records",
        lambda scenario: (records, {}),
    )
    catalog = load_territory_catalog("test")
    assert catalog.resolve("second") == "second"
    assert "second" not in catalog.names_for("first")
    assert catalog.accepted_values.count("second") == 1


def test_intent_schema_advertises_aliases_for_every_city_field():
    catalog = load_territory_catalog("three-kingdoms", legacy_aliases=TERRITORY_NAME_MAP)
    schema = _intent_orders_schema(catalog)
    assert schema["required"] == ["commands"]
    for command_type, fields in {
        "recruit": ("territory",),
        "move": ("destination", "source_territory"),
        "attack": ("target_territory", "source_territory"),
        "develop": ("territory",),
        "defend": ("territory",),
        "military_posture": ("territory",),
    }.items():
        params = _variant(schema, command_type)["properties"]["params"]["properties"]
        for field in fields:
            values = _territory_enum(schema, params[field])
            assert "壽春" in values
            assert "shouchun" in values
            assert "Syracuse" not in values


def test_intent_llm_alias_is_schema_constrained_then_canonicalized():
    llm = FakeLLM([{"type": "attack", "params": {"target_territory": "壽春"}, "notes": "东线"}])
    parser = IntentParser(llm, scenario="three-kingdoms")
    commands = parser.parse("攻打寿春", "cao", _world())

    assert len(commands) == 1
    assert commands[0].params["target_territory"] == "shouchun"
    response_format = llm.response_format
    assert response_format["type"] == "json_schema"
    enum = _territory_enum(
        response_format["json_schema"]["schema"],
        _variant(response_format["json_schema"]["schema"], "attack")["properties"]["params"]["properties"][
            "target_territory"
        ],
    )
    assert "壽春" in enum
    assert "寿春" in enum


def test_unknown_intent_target_is_dropped_not_redirected():
    llm = FakeLLM([{"type": "attack", "params": {"target_territory": " Atlantis "}, "notes": ""}])
    parser = IntentParser(llm, scenario="three-kingdoms")
    commands = parser.parse("攻打 Atlantis", "cao", _world())
    assert commands == []
    assert parser._validation_warnings


def test_non_owned_domestic_alias_is_dropped_not_redirected():
    llm = FakeLLM([{"type": "develop", "params": {"territory": "淮南"}, "notes": ""}])
    parser = IntentParser(llm, scenario="three-kingdoms")
    commands = parser.parse("发展淮南", "cao", _world(owned=("xuchang",)))
    assert commands == []
    assert parser._validation_warnings


def test_policy_schema_includes_capital_alias_and_canonicalizes_to_id():
    llm = FakeLLM([{"type": "relocate_capital", "params": {"to": "許都"}, "notes": "迁都"}])
    parser = PolicyParser(llm, scenario="three-kingdoms")
    commands = parser.parse("迁都许昌", "cao", _world())

    assert len(commands) == 1
    assert commands[0].params["to"] == "xuchang"
    schema = llm.response_format["json_schema"]["schema"]
    capital_params = _variant(schema, "relocate_capital")["properties"]["params"]
    values = _territory_enum(schema, capital_params["properties"]["to"])
    assert "許都" in values
    assert "xuchang" in values
    assert '"commands"' in POLICY_PARSE_SYSTEM


def test_policy_unknown_capital_is_dropped():
    llm = FakeLLM([{"type": "relocate_capital", "params": {"to": "Atlantis"}, "notes": ""}])
    parser = PolicyParser(llm, scenario="three-kingdoms")
    assert parser.parse("迁都 Atlantis", "cao", _world()) == []


def test_policy_schema_command_set_matches_canonical_registry():
    schema = _policy_orders_schema(load_territory_catalog("three-kingdoms"))
    variants = schema["properties"]["commands"]["items"]["anyOf"]
    assert {variant["properties"]["type"]["enum"][0] for variant in variants} == POLICY_COMMAND_TYPES


class _FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                "schema rejected",
                request=httpx.Request("POST", "https://example.test/chat/completions"),
                response=httpx.Response(self.status_code),
            )


class _FakeClient:
    def __init__(self, statuses=(400, 200)):
        self.payloads = []
        self.calls = 0
        self.statuses = statuses

    def post(self, path, json):
        self.payloads.append(copy.deepcopy(json))
        status = self.statuses[min(self.calls, len(self.statuses) - 1)]
        self.calls += 1
        if status >= 400:
            return _FakeResponse(status, {"error": "response mode rejected"})
        return _FakeResponse(
            200,
            {"choices": [{"message": {"content": '{"commands": []}'}}]},
        )


def test_provider_schema_rejection_retries_with_json_object_mode(monkeypatch):
    client = _FakeClient()
    monkeypatch.setattr("histrategy.llm.adapter.httpx.Client", lambda **kwargs: client)
    adapter = LLMAdapter(api_key="test-only-key", api_base="https://example.test/v1", provider="custom")
    adapter.supports_json = True
    adapter.client = client
    adapter._record_stats_and_log = lambda *args, **kwargs: None
    response_format = {
        "type": "json_schema",
        "json_schema": {"name": "test", "schema": {"type": "object"}},
    }

    assert adapter.chat_structured([{"role": "user", "content": "test"}], response_format) == {"commands": []}
    assert adapter.client.payloads[0]["response_format"]["type"] == "json_schema"
    assert adapter.client.payloads[1]["response_format"] == {"type": "json_object"}


def test_cached_commands_are_revalidated_without_an_llm_call():
    parser = IntentParser(None, scenario="three-kingdoms")
    cached = [{"type": "develop", "params": {"territory": "shouchun"}, "notes": ""}]
    assert parser.revalidate(cached, "cao", _world(owned=("xuchang",))) == []
    assert parser._validation_warnings

    alias_cached = [{"type": "develop", "params": {"territory": "壽春"}, "notes": ""}]
    accepted = parser.revalidate(alias_cached, "cao", _world(owned=("shouchun",)))
    assert accepted[0]["params"]["territory"] == "shouchun"


def test_provider_schema_and_json_rejection_finally_retries_as_text(monkeypatch):
    client = _FakeClient(statuses=(400, 400, 200))
    monkeypatch.setattr("histrategy.llm.adapter.httpx.Client", lambda **kwargs: client)
    adapter = LLMAdapter(api_key="test-only-key", api_base="https://example.test/v1", provider="custom")
    adapter.supports_json = True
    adapter.client = client
    adapter._record_stats_and_log = lambda *args, **kwargs: None
    response_format = {
        "type": "json_schema",
        "json_schema": {"name": "test", "schema": {"type": "object"}},
    }

    assert adapter.chat_structured([{"role": "user", "content": "test"}], response_format) == {"commands": []}
    assert "response_format" not in client.payloads[2]


def test_overlapping_city_aliases_resolve_longest_name_first():
    rome = IntentParser(None, scenario="rome-triumvirate")
    resolved = rome._resolve_names("进攻新迦太基", "cao")
    assert "新迦太基(hispania_citerior)" in resolved
    assert "(africa)" not in resolved

    nanming = IntentParser(None, scenario="nanming")
    resolved = nanming._resolve_names("进攻湖广西部", "ming")
    assert "湖广西部(huguang_west)" in resolved
    assert "湖广西(" not in resolved


def test_multi_value_with_an_unknown_place_is_not_partially_executed():
    from histrategy_engine.world import Command

    command = Command(type="attack", params={"target_territory": "寿春, Atlantis"})
    normalize_territory_params([command], {"shouchun"})
    assert command.params["target_territory"] == "寿春, Atlantis"


def test_foreign_campaign_source_and_non_owned_domestic_targets_are_rejected():
    parser = IntentParser(None, scenario="three-kingdoms")
    commands = [
        {"type": "attack", "params": {"source_territory": "shouchun", "target_territory": "xuchang"}},
        {"type": "tax", "params": {"territory": "shouchun", "rate": 0.2}},
        {"type": "military_posture", "params": {"territory": "shouchun", "stance": "defensive"}},
    ]
    assert parser.revalidate(commands, "cao", _world(owned=("xuchang",))) == []
    assert len(parser._validation_warnings) == 3


def test_advisor_option_parser_receives_scenario_and_world_state():
    from histrategy.llm.advisor_strategies import parse_option_commands

    llm = FakeLLM([{"type": "develop", "params": {"territory": "壽春"}, "notes": ""}])
    frame = {"strategies": [{"command": "发展寿春"}], "custom": None}
    parsed = parse_option_commands(
        frame,
        "cao",
        llm,
        scenario="three-kingdoms",
        world_state=_world(owned=("shouchun",)),
    )
    assert parsed["strategies"][0][0]["params"]["territory"] == "shouchun"


def test_precompute_parser_receives_scenario_and_world_state(monkeypatch):
    from histrategy.server import intent_cache

    calls = {}

    class _Parser:
        def __init__(self, llm_adapter, scenario=None):
            calls["scenario"] = scenario

        def parse(self, text, faction_id, ws=None):
            calls["ws"] = ws
            return [{"type": "develop", "params": {"territory": "shouchun"}}]

    class _ImmediateThread:
        def __init__(self, target, daemon=False):
            self.target = target

        def start(self):
            self.target()

    ws = _world(owned=("shouchun",))
    monkeypatch.setenv("HISTRATEGY_PRECOMPUTE_INTENT", "true")
    monkeypatch.setattr("histrategy.parser.intent.IntentParser", _Parser)
    monkeypatch.setattr(intent_cache.threading, "Thread", _ImmediateThread)
    intent_cache.clear()
    try:
        intent_cache.precompute_and_cache(
            "alias-context",
            "发展寿春",
            "cao",
            "room-alias",
            1,
            scenario="three-kingdoms",
            world_state=ws,
        )
        assert calls == {"scenario": "three-kingdoms", "ws": ws}
        assert intent_cache.get("alias-context", "room-alias", 1, "cao")
    finally:
        intent_cache.clear("alias-context")


def test_alias_sidecar_references_only_real_territories():
    with open("scenarios/three-kingdoms/knowledge/territory_aliases.json", encoding="utf-8") as handle:
        aliases = json.load(handle)
    with open("scenarios/three-kingdoms/knowledge/territories.json", encoding="utf-8") as handle:
        territories = json.load(handle)
    assert set(aliases) <= {territory["id"] for territory in territories}

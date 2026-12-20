"""Prose may stream early; executable cards require a complete, persisted proposal."""

import json
from types import SimpleNamespace

import pytest
from histrategy_engine.world import FactionState, Territory, WorldState

from histrategy.db import connection
from histrategy.server.council import generate_proposals
from histrategy.server.text_stream import buffered_events


@pytest.fixture
def council(tmp_path, monkeypatch):
    monkeypatch.setattr(connection, "DATABASE_URL", f"sqlite:///{tmp_path / 'council.db'}")
    monkeypatch.setattr(connection, "_IS_SQLITE", True)
    monkeypatch.setattr(connection, "_SCHEMA_LOADED", False)
    connection.init_db()
    connection.execute_write("INSERT INTO game_room (id) VALUES ('stream-room')")
    room = SimpleNamespace(id="stream-room", scenario="three-kingdoms", quarter_number=2, world_state=WorldState(
        factions={"shu": FactionState(id="shu", name="刘备", ruler_id="liubei", territories=["xinye"])},
        territories={"xinye": Territory(id="xinye", name="新野", owner_id="shu")},
    ))
    data = {"analysis_markdown": "### 军师进言\n先**屯田**，勿轻启战端。🙂", "plans": [
        {"tier": "top", "title": "屯田", "decision": "发展新野农业",
         "commands": [{"type": "develop", "params": {"territory": "xinye"}}]},
        {"tier": "bottom", "title": "守城", "decision": "固守新野",
         "commands": [{"type": "defend", "params": {"territory": "xinye"}}]},
    ]}
    return room, data


def stream_for(room, source):
    calls = []

    def chat_stream(*args, **kwargs):
        calls.append(kwargs)
        return source

    advisor = SimpleNamespace(_language="zh", _system_prompt="Council", _build_context=lambda *args: "State",
                              _llm=SimpleNamespace(chat_stream=chat_stream))
    return buffered_events(generate_proposals(advisor, room, "shu", {}, {}, "Advise me", "")), calls


def test_short_analysis_flushes_before_the_provider_finishes_its_plans(council):
    room, data = council
    parts = json.dumps(data, ensure_ascii=True).split(', "plans":', 1)
    progress = []

    def source():
        yield parts[0]
        progress.append("plans requested")
        yield ', "plans":' + parts[1]

    events, calls = stream_for(room, source())
    assert next(events) == data["analysis_markdown"]
    assert not progress and not connection.execute("SELECT * FROM council_proposal")
    assert next(events) == {"type": "analysis_complete"}
    assert not progress
    frame = next(events)
    assert progress == ["plans requested"] and len(calls) == 1
    assert frame["type"] == "strategies" and frame["analysis_markdown"] == data["analysis_markdown"]
    saved = connection.execute("SELECT id FROM council_proposal")
    assert len(saved) == 2
    assert {p["suggestion_id"] for p in frame["strategies"]} == {p["id"] for p in saved}
    assert list(events) == []


def test_disconnect_after_preview_closes_provider_and_does_not_save_choices(council):
    room, data = council
    closed = []

    def source():
        try:
            yield '{"analysis_markdown":' + json.dumps(data["analysis_markdown"])
            raise AssertionError("Disconnected preview must not resume provider")
        finally:
            closed.append(True)

    events, _ = stream_for(room, source())
    assert next(events) == data["analysis_markdown"]
    events.close()
    assert closed == [True]
    assert not connection.execute("SELECT * FROM council_proposal")


def test_invalid_commands_after_valid_preview_never_publish_cards(council):
    room, data = council
    data["plans"][1]["commands"] = [{"type": "attack", "params": {"target_territory": "xinye"}}]
    events, _ = stream_for(room, iter([json.dumps(data)]))
    assert next(events) == data["analysis_markdown"]
    assert next(events) == {"type": "analysis_complete"}
    with pytest.raises(ValueError, match="unauthorized"):
        next(events)
    assert not connection.execute("SELECT * FROM council_proposal")


def test_reordered_json_displays_analysis_once_after_validation(council):
    room, data = council
    raw = json.dumps({"plans": data["plans"], "analysis_markdown": data["analysis_markdown"]})
    events, _ = stream_for(room, iter([raw]))
    result = list(events)
    assert "".join(e for e in result if isinstance(e, str)) == data["analysis_markdown"]
    assert result[-1]["type"] == "strategies"


def test_world_change_after_preview_rejects_all_choices(council):
    room, data = council
    parts = json.dumps(data).split(', "plans":', 1)

    def source():
        yield parts[0]
        room.world_state.factions["shu"].treasury += 1
        yield ', "plans":' + parts[1]

    events, _ = stream_for(room, source())
    assert next(events) == data["analysis_markdown"]
    assert next(events) == {"type": "analysis_complete"}
    with pytest.raises(ValueError, match="World changed"):
        next(events)
    assert not connection.execute("SELECT * FROM council_proposal")


def test_player_goal_varies_only_the_user_message(council):
    room, base_data = council
    captured = []

    def chat_stream(messages, **kwargs):
        captured.append((messages, kwargs["response_format"]))
        data = json.loads(json.dumps(base_data))
        if "custom_marker" in messages[1]["content"]:
            data["plans"].pop()
            data["plans"].append({
                "tier": "custom", "title": "Custom", "decision": "Rest",
                "commands": [{"type": "rest", "params": {}}],
            })
        return iter([json.dumps(data)])

    advisor = SimpleNamespace(_language="zh", _system_prompt="Council", _build_context=lambda *args: "State",
                              _llm=SimpleNamespace(chat_stream=chat_stream))
    for goal in ("", "  custom_marker: improve food  ", "   "):
        list(generate_proposals(advisor, room, "shu", {}, {}, "Advise me", goal))
    assert captured[0][0][0] == captured[1][0][0] == captured[2][0][0]
    assert captured[0][1] == captured[2][1]
    assert captured[0][1] != captured[1][1]
    assert "custom_marker" not in captured[1][0][0]["content"]
    assert captured[1][0][1]["content"].endswith('"custom_marker: improve food"')
    assert captured[0][0][1]["content"].endswith("null")
    assert captured[2][0][1]["content"].endswith("null")


@pytest.mark.parametrize("repair_fails,world_changes", [(False, False), (True, False), (False, True)])
def test_semantic_repair_is_bounded_and_preserves_valid_choices(council, repair_fails, world_changes, caplog):
    from jsonschema import validate

    room, data = council
    room.world_state.factions['shu'].policies = {'agricultural_settlement': {
        'type': 'catalog', 'status': 'active', 'params': {},
    }}
    data['plans'][1]['commands'] = [{'type': 'enact_policy', 'params': {
        'policy_id': 'agricultural_settlement',
    }}]
    repaired = {'tier': 'bottom', 'title': '维持农垦', 'decision': '现有农垦继续生效，本季休整',
                'commands': [{'type': 'rest', 'params': {}}]}
    calls = []

    def repair(messages, **kwargs):
        calls.append((messages, kwargs))
        assert 'policy_already_active' in messages[1]['content']
        assert 'agricultural_settlement' in messages[1]['content']
        result = {'plans': [data['plans'][1] if repair_fails else repaired]}
        if not repair_fails:
            validate(result, kwargs['response_format']['json_schema']['schema'])
        if world_changes:
            room.world_state.factions['shu'].food += 1
        return result

    advisor = SimpleNamespace(_language='zh', _system_prompt='Council', _build_context=lambda *args: 'State',
                              _llm=SimpleNamespace(chat_stream=lambda *a, **k: iter([json.dumps(data)]),
                                                   chat_structured=repair))
    events = generate_proposals(advisor, room, 'shu', {}, {}, 'Advice', '')
    if repair_fails or world_changes:
        with pytest.raises(ValueError):
            list(events)
        assert not connection.execute('SELECT * FROM council_proposal')
    else:
        frames = list(events)
        cards = frames[-1]['strategies']
        assert cards[0]['structured_commands'] == data['plans'][0]['commands']
        assert cards[1]['structured_commands'] == repaired['commands']
        assert ''.join(f for f in frames if isinstance(f, str)) == data['analysis_markdown']
        assert len(connection.execute('SELECT * FROM council_proposal')) == 2
    assert len(calls) == 1
    assert 'policy_already_active' in caplog.text
    assert 'agricultural_settlement' in caplog.text
    assert 'tier=bottom' in caplog.text


def test_generation_schema_limits_policy_ids_to_current_choices(council):
    from histrategy.server.council import _generation_schema, proposal_schema

    room, _ = council
    faction = room.world_state.factions['shu']
    faction.treasury = 1000
    faction.policies = {'tax_relief': {'status': 'active', 'params': {}}}
    schema = _generation_schema(proposal_schema(room), room, 'shu')
    commands = schema['properties']['plans']['items']['properties']['commands']['items']['anyOf']
    policy_ids = {
        action['properties']['type']['enum'][0]: action['properties']['params']['properties']['policy_id']['enum']
        for action in commands if 'policy_id' in action['properties']['params']['properties']
    }
    assert 'tax_relief' not in policy_ids['enact_policy']
    assert 'emergency_taxation' in policy_ids['enact_policy']  # Repeal tax relief first.
    assert policy_ids['repeal_policy'] == ['tax_relief']


def test_missing_custom_choice_is_generated_by_one_bounded_repair(council):
    room, data = council
    data["plans"].pop()
    calls = []
    def repair(messages, **kwargs):
        calls.append(messages)
        assert 'custom' in messages[1]['content']
        assert 'missing or empty commands' in messages[1]['content']
        return {'plans': [{'tier': 'custom', 'title': 'Goal', 'decision': 'Rest',
                           'commands': [{'type': 'rest', 'params': {}}]}]}
    advisor = SimpleNamespace(_language='zh', _system_prompt='Council', _build_context=lambda *args: 'State',
                              _llm=SimpleNamespace(chat_stream=lambda *a, **k: iter([json.dumps(data)]),
                                                   chat_structured=repair))
    frames = list(generate_proposals(advisor, room, 'shu', {}, {}, 'Advice', 'My goal'))
    assert frames[-1]['custom']['structured_commands'] == [{'type': 'rest', 'params': {}}]
    assert len(calls) == 1
    assert len(connection.execute('SELECT * FROM council_proposal')) == 2


def test_explicit_campaign_cancellation_is_saved_in_both_v2_choices(council, monkeypatch):
    from histrategy_engine.world import Army, UnitType
    from jsonschema import validate

    from histrategy.engine.scenario_loader import ScenarioLoader
    from histrategy.server.council import load_proposal

    monkeypatch.setenv("HISTRATEGY_ENGINE", "v2")
    room, data = council
    world = ScenarioLoader("three-kingdoms").build_world_state("wu")
    room.world_state = world
    world.armies["expedition"] = Army("expedition", "wu", "jiangkou", units={UnitType.INFANTRY: 3366})
    data["plans"] = [
        {"tier": tier, "title": "休整", "decision": "暂不攻江口",
         "commands": [{"type": "rest", "params": {}}]}
        for tier in ("top", "custom")
    ]

    def chat_stream(messages, **kwargs):
        from histrategy.engine.strategy_context import V2_WITHDRAWAL_CONTRACT

        assert V2_WITHDRAWAL_CONTRACT in messages[0]["content"]
        assert "active_hostile_expeditions" in messages[1]["content"]
        assert "Every selectable plan must honor" in messages[1]["content"]
        schema = kwargs["response_format"]["json_schema"]["schema"]
        sample = json.loads(json.dumps(data))
        sample["plans"][0]["commands"] = [{"type": "withdraw", "params": {"source_territory": "jiangkou"}}]
        validate(sample, schema)
        return iter([json.dumps(data)])

    advisor = SimpleNamespace(_language="zh", _system_prompt="Council", _build_context=lambda *args: "State",
                              _llm=SimpleNamespace(chat_stream=chat_stream))
    events = list(generate_proposals(advisor, room, "wu", {}, {}, "Advise",
                                    "不再攻打江口。暂停水利建设，临时加征税率5%，以恢复财政。"))
    frame = events[-1]
    expected = [{"type": "withdraw", "params": {"source_territory": "jiangkou"}}]
    for plan in (frame["strategies"][0], frame["custom"]):
        assert plan["structured_commands"] == expected
        _, commands = load_proposal(plan["suggestion_id"], room, "wu")
        assert commands == expected


def test_v2_council_distinguishes_contested_deployment_from_city_ownership(council, monkeypatch):
    from histrategy_engine.world import Army, UnitType
    from jsonschema import ValidationError, validate

    from histrategy.engine.scenario_loader import ScenarioLoader
    from histrategy.server.council import _generation_schema, proposal_schema

    monkeypatch.setenv("HISTRATEGY_ENGINE", "v2")
    room, data = council
    world = ScenarioLoader("three-kingdoms").build_world_state("cao")
    room.world_state = world
    room.turn_summaries = [{"outcome_summary": "刘备已灭（错误的旧叙事）",
                            "npc_command_outcomes": {"cao": [{"action": "attack", "status": "rejected"}]}}]
    world.armies["expedition"] = Army("expedition", "cao", "xinye", units={UnitType.INFANTRY: 5101})
    # A stale faction cache must never grant command authority.
    world.factions["cao"].territories.append("xinye")
    schema = _generation_schema(proposal_schema(room), room, "cao")

    def plan(command):
        return {"analysis_markdown": "测试", "plans": [
            {"tier": tier, "title": "测试", "decision": "测试", "commands": [command]}
            for tier in ("top", "bottom")
        ]}

    for invalid in (
        {"type": "attack", "params": {"source_territory": "xinye", "target_territory": "xiangyang", "amount": 4000}},
        {"type": "develop", "params": {"territory": "xinye", "focus": "agriculture"}},
        {"type": "attack", "params": {"source_territory": "wancheng", "target_territory": "ye"}},
    ):
        with pytest.raises(ValidationError):
            validate(plan(invalid), schema)
    for valid in (
        {"type": "attack", "params": {"source_territory": "wancheng", "target_territory": "xinye"}},
        {"type": "attack", "params": {"source_territory": "xinye", "target_territory": "xinye", "mode": "siege"}},
        {"type": "withdraw", "params": {"source_territory": "xinye", "destination": "wancheng"}},
        {"type": "move", "params": {"source_territory": "xinye", "destination": "wancheng", "amount": 3000}},
    ):
        validate(plan(valid), schema)

    data["plans"] = plan({"type": "rest", "params": {}})["plans"]

    def chat_stream(messages, **kwargs):
        prompt = messages[1]["content"]
        assert "刘备已灭" not in prompt
        assert '"xinye": {"name": "新野", "owner_id": "shu"}' in prompt
        assert '"source_territory": "xinye", "troops": 5101' in prompt
        assert "Current actor state (authoritative)" in prompt
        assert "old narrative" not in prompt
        return iter([json.dumps(data)])

    advisor = SimpleNamespace(_language="zh", _system_prompt="Council",
                              _build_context=lambda *args: "old narrative",
                              _llm=SimpleNamespace(chat_stream=chat_stream))
    result = list(generate_proposals(advisor, room, "cao", {}, {}, "Advice", ""))
    assert result[-1]["type"] == "strategies"

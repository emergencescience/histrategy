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
    assert captured[0][1] == captured[1][1] == captured[2][1]
    assert "custom_marker" not in captured[1][0][0]["content"]
    assert captured[1][0][1]["content"].endswith('"custom_marker: improve food"')
    assert captured[0][0][1]["content"].endswith("null")
    assert captured[2][0][1]["content"].endswith("null")


@pytest.mark.parametrize("repair_fails,world_changes", [(False, False), (True, False), (False, True)])
def test_semantic_repair_is_bounded_and_preserves_valid_choices(council, repair_fails, world_changes):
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
        result = {'plans': [data['plans'][1] if repair_fails else repaired]}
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


def test_missing_custom_choice_is_generated_by_one_bounded_repair(council):
    room, data = council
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
    assert len(connection.execute('SELECT * FROM council_proposal')) == 3


def test_production_policy_conflicts_repair_all_choices_without_enacting(council):
    room, data = council
    faction = room.world_state.factions['shu']
    faction.policies = {
        'tax_relief': {'type': 'catalog', 'status': 'active', 'params': {}},
        'agricultural_settlement': {'type': 'catalog', 'status': 'active', 'params': {}},
    }
    before = json.loads(json.dumps(faction.policies))
    data['plans'][0]['commands'] = [{'type': 'enact_policy', 'params': {'policy_id': 'trade_monopoly'}}]
    data['plans'][1]['commands'] = [{'type': 'enact_policy', 'params': {'policy_id': 'agricultural_settlement'}}]
    calls = []
    fixed = [
        {'tier': 'top', 'title': '维持现行税政', 'decision': '维持现有政策，本季休整',
         'commands': [{'type': 'rest', 'params': {}}]},
        {'tier': 'bottom', 'title': '巩固新野', 'decision': '固守新野，农垦继续生效',
         'commands': [{'type': 'defend', 'params': {'territory': 'xinye'}}]},
    ]

    def repair(messages, **kwargs):
        calls.append(messages)
        assert 'policy_already_active' in messages[1]['content']
        assert 'conflicting_policy_repeal_first' in messages[1]['content']
        return {'plans': fixed}

    advisor = SimpleNamespace(_language='zh', _system_prompt='Council', _build_context=lambda *args: 'State',
                              _llm=SimpleNamespace(chat_stream=lambda *a, **k: iter([json.dumps(data)]),
                                                   chat_structured=repair))
    frames = list(generate_proposals(advisor, room, 'shu', {}, {}, 'Advise me', ''))
    assert len(calls) == 1
    assert frames[-1]['strategies'][0]['structured_commands'] == fixed[0]['commands']
    assert frames[-1]['strategies'][1]['structured_commands'] == fixed[1]['commands']
    assert faction.policies == before
    assert len(connection.execute('SELECT * FROM council_proposal')) == 2

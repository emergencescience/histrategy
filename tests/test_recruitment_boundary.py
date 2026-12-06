"""Application selection and baseline ownership must not duplicate recruitment."""

from types import SimpleNamespace

from histrategy.engine.quarterly_resolver import QuarterlyResolver, _apply_npc_structured_recruitment


def faction():
    return SimpleNamespace(population=100000, strength_actual=10000, treasury=100000, morale_actual=50, is_active=True)


def test_adapter_counts_factions_and_excludes_player():
    ws = SimpleNamespace(factions={"cao": faction(), "shu": faction()}, player_faction_id="cao", armies={})
    actions = [{"type": "recruit", "params": {"amount": 100}}, {"type": "conscript", "params": {"amount": 100}}]
    baseline = SimpleNamespace(notable_events=[])
    assert _apply_npc_structured_recruitment(ws, {"cao": actions, "shu": actions}, baseline) == 1
    assert ws.factions["cao"].strength_actual == 10000
    assert ws.factions["shu"].strength_actual == 10200
    assert len(baseline.notable_events) == 2


def test_baseline_filters_npc_only_and_does_not_mutate_commands():
    seen = {}

    def execute(ws, commands, **kwargs):
        seen.update(commands)
        return "baseline"

    resolver = QuarterlyResolver(turn_controller=SimpleNamespace(execute_multi_faction_turn=execute))
    actions = [{"type": "recruit", "params": {"amount": 100}}, {"type": "attack", "params": {}}]
    ws = SimpleNamespace(player_faction_id="cao", year=208, turn=1)
    assert resolver._execute_baseline(ws, {"cao": actions, "shu": actions}, SimpleNamespace()) == "baseline"
    assert seen["cao"] == actions
    assert [c["type"] for c in seen["shu"]] == ["attack"]
    assert len(actions) == 2


def test_adapter_accepts_typed_commands():
    from histrategy_engine.world import Command

    ws = SimpleNamespace(factions={"shu": faction()}, player_faction_id="cao", armies={})
    command = Command(type="recruit", faction_id="shu", params={"amount": 100})
    assert _apply_npc_structured_recruitment(ws, {"shu": [command]}, None) == 1
    assert ws.factions["shu"].strength_actual == 10100

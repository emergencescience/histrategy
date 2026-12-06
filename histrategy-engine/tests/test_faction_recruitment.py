"""Regression cases for budget accounting and exact army reconciliation."""

from types import SimpleNamespace

import pytest
from histrategy_engine.military.recruitment import RecruitmentRules, apply_recruitment_commands
from histrategy_engine.world import Army, UnitType


def state(strength=10000, treasury=100000, morale=50, armies=None):
    faction = SimpleNamespace(
        population=100000,
        strength_actual=strength,
        treasury=treasury,
        morale_actual=morale,
        is_active=True,
    )
    return SimpleNamespace(factions={"shu": faction}, armies=armies or {})


def command(kind, amount):
    return {"type": kind, "params": {"amount": amount}}


def test_repeated_orders_share_quarter_budget_and_ceiling():
    ws = state()
    results = apply_recruitment_commands(
        ws,
        "shu",
        [command("recruit", 10000), command("recruit", 10000), command("conscript", 10000)],
        RecruitmentRules(),
    )
    assert [r.amount for r in results] == [3000, 0, 2000]
    assert ws.factions["shu"].strength_actual == 15000
    assert ws.factions["shu"].treasury == 100000 - 3000 * 0.5 - 2000 * 0.3
    assert ws.factions["shu"].population == 100000


def test_zero_morale_stays_zero():
    ws = state(morale=0)
    apply_recruitment_commands(ws, "shu", [command("conscript", 100)], RecruitmentRules())
    assert ws.factions["shu"].morale_actual == 0


@pytest.mark.parametrize("amount", [None, True, float("nan"), float("inf"), 1.1, "bad", {}, -5])
def test_invalid_order_cannot_block_following_valid_order(amount):
    ws = state()
    results = apply_recruitment_commands(
        ws, "shu", [command("recruit", amount), command("recruit", 100)], RecruitmentRules()
    )
    assert sum(r.amount for r in results) == 100
    assert ws.factions["shu"].treasury == 99950


def test_insufficient_money_does_not_mutate_state():
    ws = state(treasury=10)
    assert not apply_recruitment_commands(
        ws, "shu", [command("recruit", 1000)], RecruitmentRules()
    )[0].accepted
    assert ws.factions["shu"].strength_actual == 10000
    assert ws.factions["shu"].treasury == 10


def test_disband_preserves_exact_units_and_population():
    a = Army(
        id="a",
        faction_id="shu",
        location="xinye",
        units={UnitType.INFANTRY: 1001, UnitType.CAVALRY: 1002},
    )
    ws = state(strength=2003, armies={"a": a})
    results = apply_recruitment_commands(
        ws, "shu", [command("disband", 200), command("disband", 200)], RecruitmentRules()
    )
    assert [r.amount for r in results] == [200, 100]
    assert a.total_troops == ws.factions["shu"].strength_actual == 1703
    assert ws.factions["shu"].population == 100000
    assert ws.factions["shu"].treasury == 100060


def test_disband_reserves_before_deployed_troops():
    a = Army(id="a", faction_id="shu", location="xinye", units={UnitType.INFANTRY: 1000})
    ws = state(strength=3000, armies={"a": a})
    apply_recruitment_commands(ws, "shu", [command("disband", 1000)], RecruitmentRules())
    assert a.total_troops == 1000
    assert ws.factions["shu"].strength_actual == 2550


def test_corrupt_deployed_strength_fails_without_partial_effects():
    a = Army(id="a", faction_id="shu", location="xinye", units={UnitType.INFANTRY: 3000})
    ws = state(strength=2000, armies={"a": a})
    result = apply_recruitment_commands(ws, "shu", [command("disband", 1000)], RecruitmentRules())[
        0
    ]
    assert result.reason == "inconsistent_deployed_strength"
    assert ws.factions["shu"].strength_actual == 2000
    assert ws.factions["shu"].treasury == 100000


@pytest.mark.parametrize(
    "config",
    [
        {"recruit_cost": 0},
        {"standing_army_rate": 2},
        {"minimum_action": 1.5},
        {"disband_refund": float("nan")},
        {"typo": 1},
    ],
)
def test_invalid_rules_rejected(config):
    with pytest.raises(ValueError):
        RecruitmentRules.from_mapping(config)


def test_malformed_command_shape_does_not_abort_batch():
    ws = state()
    results = apply_recruitment_commands(
        ws,
        "shu",
        [{"type": [], "params": {}}, {"type": "recruit", "params": []}, command("recruit", 100)],
        RecruitmentRules(),
    )
    assert sum(r.amount for r in results) == 100

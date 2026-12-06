"""Canonical rules must be consumed, not merely discovered by a loader."""

from pathlib import Path

import pytest
import yaml
from histrategy_engine.domestic import DomesticEngine
from histrategy_engine.rules.interpreter import RuleInterpreter
from histrategy_engine.world import Territory


def test_single_canonical_economy_and_runtime_effect(tmp_path, monkeypatch):
    root = RuleInterpreter.scenario_root()
    canonical = root / "three-kingdoms/rules/economy.yaml"
    data = yaml.safe_load(canonical.read_text())
    assert not (Path(__file__).parents[1] / "src/histrategy_engine/rules/economy.yaml").exists()
    data["food_consumption"]["constants"]["civilian_per_capita"] = 0.123
    target = tmp_path / "three-kingdoms/rules"
    target.mkdir(parents=True)
    (target / "economy.yaml").write_text(yaml.safe_dump(data))
    monkeypatch.setenv("HISTRATEGY_SCENARIOS_DIR", str(tmp_path))
    engine = DomesticEngine(rules=RuleInterpreter())
    territory = Territory(id="test", name="Test", owner_id="cao", population=1000)
    assert engine.calculate_food_consumption(territory) == 123


def test_nested_scenario_overrides_preserve_formula(tmp_path, monkeypatch):
    root = tmp_path
    base = root / "three-kingdoms/rules"
    base.mkdir(parents=True)
    (base / "economy.yaml").write_text(
        "tax:\n  revenue_formula: 'population * rate'\n  constants:\n    rate: 0.1\n"
    )
    selected = root / "nanming/rules"
    selected.mkdir(parents=True)
    (selected / "economy.yaml").write_text("tax:\n  constants:\n    rate: 0.2\n")
    monkeypatch.setenv("HISTRATEGY_SCENARIOS_DIR", str(root))
    rules = RuleInterpreter(scenario="nanming")
    assert rules.get_constant("tax.constants.rate") == 0.2
    assert rules.evaluate("tax.revenue_formula", {"population": 100, "rate": 0.2}) == 20


def test_missing_rules_are_not_silently_ignored(tmp_path, monkeypatch):
    monkeypatch.setenv("HISTRATEGY_SCENARIOS_DIR", str(tmp_path))
    with pytest.raises(FileNotFoundError):
        RuleInterpreter()


@pytest.mark.parametrize("scenario", ["three-kingdoms", "nanming", "rome-triumvirate"])
def test_economy_does_not_merge_unrelated_military_recruitment(scenario):
    from histrategy_engine.military.recruitment import RecruitmentRules

    rules = RuleInterpreter(scenario=scenario)
    assert (
        RecruitmentRules.from_mapping(rules.get_constant("recruitment")).standing_army_rate == 0.15
    )

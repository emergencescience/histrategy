"""Every supported scenario has explicit bilingual advisor prompts."""

import pytest

from histrategy.llm.advisor import StrategicAdvisor
from histrategy.llm.prompt_loader import _load_prompt


@pytest.mark.parametrize(
    "scenario,marker", [("three-kingdoms", "军师"), ("rome-triumvirate", "罗马共和国"), ("nanming", "明清鼎革")]
)
def test_scenario_prompt_selected(scenario, marker):
    advisor = StrategicAdvisor(None, scenario=scenario)
    assert marker in advisor._system_prompt
    assert advisor._system_prompt == _load_prompt("advisor.md", scenario)


@pytest.mark.parametrize("scenario,marker", [("rome-triumvirate", "Roman Republic"), ("nanming", "Ming–Qing")])
def test_english_prompt_selected(scenario, marker):
    assert marker in StrategicAdvisor(None, language="en", scenario=scenario)._system_prompt


def test_prompt_loader_rejects_cross_directory_paths():
    with pytest.raises(ValueError):
        _load_prompt("advisor.md", "../three-kingdoms")

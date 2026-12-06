"""Online semantic decisions must not be expanded by keyword guesses."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from histrategy_engine.world import Command

from histrategy.parser.intent import IntentParser


def test_empty_model_decision_is_not_retried_or_keyword_expanded():
    llm = SimpleNamespace(is_available=True, chat_structured=Mock(return_value={"commands": []}))
    parser = IntentParser(llm)
    parser._keyword_parse = Mock(side_effect=AssertionError("Online keywords must not run"))
    assert parser.parse("不要攻打新野，也不要征兵。", "cao") == []
    assert llm.chat_structured.call_count == 1
    parser._keyword_parse.assert_not_called()


def test_partial_model_result_is_authoritative():
    parser = IntentParser(SimpleNamespace(is_available=True))
    parser._llm_parse = Mock(return_value=[Command(type="rest", faction_id="cao", params={})])
    parser._keyword_parse = Mock(side_effect=AssertionError("No gap filling"))
    assert [c.type for c in parser.parse("不要征兵，先休整", "cao")] == ["rest"]


def test_model_failure_does_not_execute_keyword_guess():
    parser = IntentParser(SimpleNamespace(is_available=True))
    parser._llm_parse = Mock(side_effect=RuntimeError("timeout"))
    parser._keyword_parse = Mock(side_effect=AssertionError("No fallback execution"))
    assert parser.parse("如果粮够再进攻新野", "cao") == []


@pytest.mark.parametrize("response", [[], {"commands": "attack"}, {"not_commands": []}])
def test_bad_model_shape_fails_closed(response):
    llm = SimpleNamespace(is_available=True, chat_structured=Mock(return_value=response))
    assert IntentParser(llm).parse("进攻新野", "cao") == []


def test_macro_parser_empty_decision_does_not_fall_back():
    from histrategy.policy.policy_parser import PolicyParser

    llm = SimpleNamespace(is_available=True, chat_structured=Mock(return_value={"commands": []}))
    parser = PolicyParser(llm, scenario="nanming")
    parser._keyword_parse = Mock(side_effect=AssertionError("No online keyword fallback"))
    assert parser.parse("不要征兵，先观察局势。", "nanming") == []
    assert llm.chat_structured.call_count == 1


def test_macro_parser_uses_live_non_han_ids():
    from histrategy.policy.policy_parser import PolicyParser

    llm = SimpleNamespace(
        is_available=True,
        chat_structured=Mock(return_value={"commands": [{"type": "develop", "params": {"territory": "sicilia"}}]}),
    )
    parser = PolicyParser(llm, scenario="rome-triumvirate")
    assert parser.parse("改善西西里的农业", "octavian")[0].params["territory"] == "sicilia"
    payload = llm.chat_structured.call_args.args[0][1]["content"]
    assert "rome-triumvirate" in payload and "octavian" in payload


def test_macro_parser_json_object_string_and_malformed_params():
    from histrategy.policy.policy_parser import PolicyParser

    parser = PolicyParser(None)
    assert parser._parse_llm_response('{"commands": []}') == []
    assert (
        parser._parse_llm_response({"commands": [{"type": [], "params": {}}, {"type": "conscript", "params": []}]})
        == []
    )

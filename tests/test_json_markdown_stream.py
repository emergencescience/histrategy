"""Model transport syntax must never leak into streamed player-facing prose."""

import json

import pytest

from histrategy.server.json_markdown import MarkdownFieldDecoder, unique_json_object


@pytest.mark.parametrize("width", [1, 2, 3, 7, 50, 1000])
@pytest.mark.parametrize("ascii_only", [True, False])
def test_json_escapes_and_unicode_survive_arbitrary_delta_boundaries(width, ascii_only):
    markdown = '# 军师进言🙂\n- **屯田**\n- "固守"\\北境\t🚢\n{"commands": "只是引用"}'
    raw = json.dumps({"analysis_markdown": markdown, "plans": [{"secret": "not prose"}]}, ensure_ascii=ascii_only)
    decoder = MarkdownFieldDecoder()
    result = "".join(decoder.feed(raw[i:i + width]) for i in range(0, len(raw), width))
    decoder.finish()
    assert result == markdown
    assert decoder.complete
    assert "not prose" not in result


def test_reordered_properties_defer_preview_without_leaking_commands():
    decoder = MarkdownFieldDecoder()
    assert decoder.feed('{"plans":[{"commands":["secret"]}],"analysis_markdown":"safe"}') == ""
    decoder.finish()
    assert not decoder.started


@pytest.mark.parametrize("raw", [
    '{"analysis_markdown":"bad\\x"}',
    '{"analysis_markdown":"bad\n"}',
    '{"analysis_markdown":"\\ud83dX"}',
    '{"analysis_markdown":"\\ude00"}',
    '{"analysis_markdown":42}',
])
def test_invalid_json_strings_are_rejected(raw):
    with pytest.raises(ValueError):
        MarkdownFieldDecoder().feed(raw)


def test_incomplete_unicode_is_not_displayed_and_truncation_fails():
    decoder = MarkdownFieldDecoder()
    assert decoder.feed('{"analysis_markdown":"臣观\\u5') == "臣观"
    with pytest.raises(ValueError, match="Truncated"):
        decoder.finish()


def test_duplicate_json_keys_cannot_replace_already_streamed_analysis():
    raw = '{"analysis_markdown":"屯田","analysis_markdown":"进攻"}'
    with pytest.raises(ValueError, match="Duplicate"):
        json.loads(raw, object_pairs_hook=unique_json_object)

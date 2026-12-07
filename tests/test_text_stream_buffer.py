"""Buffering changes display frequency, never text or source cleanup."""

import pytest

from histrategy.server.text_stream import buffered_text


def test_character_deltas_are_coalesced_without_unicode_loss():
    text = "汉字🙂" * 41
    chunks = list(buffered_text(iter(text), interval=1000))
    assert [len(chunk) for chunk in chunks] == [50, 50, 23]
    assert "".join(chunks) == text


def test_slow_input_flushes_smaller_batch_on_next_delta(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr("histrategy.server.text_stream.monotonic", lambda: clock[0])

    def source():
        yield "甲"
        clock[0] = 0.3
        yield "乙"
        yield "丙"

    assert list(buffered_text(source(), interval=0.25)) == ["甲乙", "丙"]


def test_partial_text_is_flushed_before_source_failure():
    def source():
        yield "甲" * 51
        raise RuntimeError("upstream failed")

    stream = buffered_text(source(), interval=1000)
    assert next(stream) == "甲" * 50
    assert next(stream) == "甲"
    with pytest.raises(RuntimeError, match="upstream failed"):
        next(stream)


def test_cancellation_closes_upstream():
    closed = []

    def source():
        try:
            yield "甲" * 100
        finally:
            closed.append(True)

    stream = buffered_text(source())
    assert next(stream) == "甲" * 50
    stream.close()
    assert closed == [True]

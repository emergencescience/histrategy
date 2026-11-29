"""Guard: the PostgreSQL schema loader must not silently skip a table.

init_db() splits schema.sql on ";" and (for a long time) skipped any chunk whose
text started with "--". A doc-comment block directly above a CREATE TABLE made
the whole statement start with "--", so the table was never created while
startup logged only "Schema statement skipped" for the *index* that followed.
That is how `event_tracks` shipped without a table and the write endpoint
returned 500 in production while the SQLite tests were green.
"""

import pathlib
import re

import pytest

SCHEMA = pathlib.Path(__file__).resolve().parents[1] / "db" / "schema.sql"
DDL_START = re.compile(r"^(CREATE|ALTER|INSERT|UPDATE|DELETE|DROP|DO|SET|BEGIN|COMMIT)\b", re.I)


def _chunks():
    """Mirror init_db()'s PostgreSQL splitter, including the comment stripping."""
    text = SCHEMA.read_text(encoding="utf-8")
    for raw in text.split(";"):
        stmt = "\n".join(ln for ln in raw.splitlines() if not ln.strip().startswith("--")).strip()
        if stmt:
            yield stmt


def test_no_statement_is_skipped_by_the_postgres_splitter():
    offenders = [c[:80] for c in _chunks() if not DDL_START.match(c)]
    assert offenders == [], f"chunks that would be skipped or rejected: {offenders}"


def test_event_tracks_is_created_by_schema():
    creates = [c for c in _chunks() if re.match(r"^CREATE TABLE IF NOT EXISTS event_tracks\b", c, re.I)]
    assert creates, "event_tracks CREATE TABLE missing from schema.sql"
    for col in ("room_id", "event", "text_len", "device", "created_at"):
        assert col in creates[0], f"event_tracks lacks column {col}"


@pytest.mark.parametrize("name", ["game_room", "quarter_turn", "turn_delta", "policy_state", "event_tracks"])
def test_core_tables_present(name):
    assert any(re.match(rf"^CREATE TABLE IF NOT EXISTS {name}\b", c, re.I) for c in _chunks())

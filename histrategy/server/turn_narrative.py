"""Share a single chronicle producer among subscribers to a settled quarter."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from threading import Condition, Lock, Thread
from typing import TYPE_CHECKING

from histrategy.db.connection import execute_one, json_loads
from histrategy.db.models import update_quarter_turn_narratives
from histrategy.llm.narrative import NarrativeEngine

if TYPE_CHECKING:
    from histrategy.engine.game_room import GameRoom
    from histrategy.llm.adapter import LLMAdapter

logger = logging.getLogger(__name__)
_jobs: dict[tuple[str, int], NarrativeJob] = {}
_jobs_lock = Lock()


class NarrativeJob:
    def __init__(self) -> None:
        self.condition = Condition()
        self.chunks: list[str] = []
        self.finished = False

    def publish(self, chunk: str) -> None:
        with self.condition:
            self.chunks.append(chunk)
            self.condition.notify_all()

    def subscribe(self) -> Iterator[str]:
        offset = 0
        while True:
            with self.condition:
                self.condition.wait_for(lambda offset=offset: self.finished or offset < len(self.chunks))
                chunks = self.chunks[offset:]
                offset += len(chunks)
                finished = self.finished
            yield from chunks
            if finished:
                return

    def finish(self) -> None:
        with self.condition:
            self.finished = True
            self.condition.notify_all()


def _read_narratives(room_id: str, quarter: int) -> dict:
    row = execute_one(
        """SELECT narratives FROM quarter_turn
           WHERE room_id = ? AND quarter_number = ? ORDER BY created_at DESC LIMIT 1""",
        (room_id, quarter),
    )
    return (json_loads(row["narratives"]) or {}) if row else {}


def _generate(job: NarrativeJob, room: GameRoom, quarter: int, context: dict, llm: LLMAdapter | None) -> None:
    key = (room.id, quarter)
    saved = {}
    try:
        saved = _read_narratives(*key)
        language = getattr(room, "metadata", {}).get("lang", "zh")
        engine = NarrativeEngine(llm_adapter=llm, language=language, scenario=room.scenario)
        if llm is not None:
            llm.set_room_context(room.id, quarter, room.scenario, lang=language)
        decisions = context["all_decisions"]
        for chunk in engine.generate_global_narrative_stream(
            ws=room.world_state,
            faction_decisions=decisions,
            baseline=context["baseline"],
            macro_delta=context["macro_delta"],
            history_events=context["history_events"],
            room_id=room.id,
            scenario=room.scenario,
            year=context["processed_year"],
            season=context["processed_season"],
            settlement_receipt=context.get("settlement_receipt"),
        ):
            if chunk:
                job.publish(chunk)
        if not job.chunks and saved.get("global"):
            job.publish(saved["global"])
        if job.chunks:
            text = "".join(job.chunks)
            saved.update(dict.fromkeys(room.slots, text))
            saved["global"] = text
            update_quarter_turn_narratives(*key, saved)
    except Exception:
        logger.exception("Chronicle generation or persistence failed for room %s quarter %d", *key)
        if not job.chunks and saved.get("global"):
            job.publish(saved["global"])
    finally:
        job.finish()
        with _jobs_lock:
            _jobs.pop(key, None)


def start_narrative(room: GameRoom, context: dict, llm: LLMAdapter | None) -> None:
    quarter = room.quarter_number
    key = (room.id, quarter)
    with _jobs_lock:
        if key in _jobs:
            return
        job = _jobs[key] = NarrativeJob()
    try:
        Thread(target=_generate, args=(job, room, quarter, context, llm), daemon=True).start()
    except RuntimeError:
        with _jobs_lock:
            _jobs.pop(key, None)
        job.finish()
        logger.exception("Could not start chronicle generation for room %s quarter %d", *key)


def stream_narrative(room: GameRoom, quarter: int | None = None) -> Iterator[str]:
    key = (room.id, room.quarter_number if quarter is None else quarter)
    with _jobs_lock:
        job = _jobs.get(key)
    if job is not None:
        yield from job.subscribe()
        return

    saved = _read_narratives(*key)
    if saved.get("global"):
        yield saved["global"]
    else:
        language = getattr(room, "metadata", {}).get("lang", "zh")
        yield "本回合暂无战报。" if language == "zh" else "No chronicle is available for this quarter."

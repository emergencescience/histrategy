"""
Narrative Engine — read-only LLM narrative generation for 三國志略 v2.

Consumes physics engine output (TurnResult) and produces 文白相间
(classical/vernacular hybrid) historical chronicle text. Never modifies game state.

Global chronicles can stream prose grounded in a frozen settlement report.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .adapter import LLMAdapter

from .narrative_context import build_global_narrative_prompt
from .prompt_loader import global_narrative_system

_log = logging.getLogger(__name__)

# ─── Narrative generation prompt (read-only, no state mutation) ──

# Prompts are now loaded from external files via .prompt_loader



class NarrativeEngine:
    """Read-only narrative generator for the histrategy v2 physics engine.

    Produces historical chronicle text from engine output
    without modifying game state.

    A deterministic settlement report is available even without an LLM.
    """

    def __init__(self, llm_adapter: LLMAdapter | None = None, language: str = "zh", scenario: str = ""):
        self.llm = llm_adapter
        self.llm_available = llm_adapter is not None and llm_adapter.is_available
        self._language = language  # "zh" or "en"
        self._scenario = scenario  # e.g. "three-kingdoms", "nanming", "rome-triumvirate"

    @property
    def is_available(self) -> bool:
        return self.llm_available

    @property
    def lang(self) -> str:
        return self._language

    @lang.setter
    def lang(self, value: str):
        self._language = value

    @property
    def scenario(self) -> str:
        return self._scenario

    @scenario.setter
    def scenario(self, value: str):
        self._scenario = value

    def generate_global_narrative(
        self,
        ws,
        faction_decisions: dict[str, str],
        baseline,
        macro_delta: dict | None = None,
        history_events: list | None = None,
        room_id: str = "",
        scenario: str = "",
        state_deltas: dict | None = None,
        year: int | None = None,
        season=None,
        settlement_receipt: dict | None = None,
    ) -> str:
        """Render the settled quarter directly, without an LLM call."""
        return build_global_narrative_prompt(
            ws, faction_decisions, baseline, settlement_receipt,
            scenario=scenario or self._scenario, year=year, season=season,
            history_events=history_events, is_en=self._language == "en",
        )

    def generate_global_narrative_stream(
        self,
        ws,
        faction_decisions: dict[str, str],
        baseline,
        macro_delta: dict | None = None,
        history_events: list | None = None,
        room_id: str = "",
        scenario: str = "",
        year: int | None = None,
        season=None,
        settlement_receipt: dict | None = None,
    ):
        """Stream neutral prose using the settled receipt, with a durable report fallback."""
        report = self.generate_global_narrative(
            ws, faction_decisions, baseline, macro_delta=macro_delta,
            history_events=history_events, room_id=room_id, scenario=scenario,
            year=year, season=season, settlement_receipt=settlement_receipt,
        )
        if not self.llm_available or not settlement_receipt:
            yield report
            return
        emitted = False
        try:
            system = global_narrative_system(scenario or self._scenario or "three-kingdoms", self._language == "en")
            for chunk in self.llm.chat_stream(
                [{"role": "system", "content": system}, {"role": "user", "content": report}],
                temperature=0.3, max_tokens=512, stream_timeout=45,
                metadata={"category": "global_narrative", "system_prompt_type": "global_narrative"},
            ):
                if chunk:
                    emitted = True
                    yield chunk
            if emitted:
                return
        except Exception:
            _log.exception("Global narrative stream failed room=%s", room_id)
        if emitted:
            yield ("\n\n[Chronicle interrupted; settlement report follows]\n\n" if self._language == "en"
                   else "\n\n【史官战报中断，以下为本季结算实录】\n\n")
        yield report

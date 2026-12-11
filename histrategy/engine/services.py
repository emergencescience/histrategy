"""Build the service components used by the SQL-backed room server."""
from __future__ import annotations

import os

# ─── v2 engine (always available) ────────────────────────────────
from histrategy_engine import (
    CharacterEngine,
    DecisionEngine,
    DomesticEngine,
    HistoryEngine,
    MapEngine,
    MilitaryEngine,
    TurnController,
)


class EngineServices:
    """Build the service components used by the SQL-backed room server."""

    def __init__(
        self,
        llm=None,
        scenario: str = "three-kingdoms",
    ):
        self.llm = llm
        self.scenario = scenario

        # Detect scenario language early (needed by NarrativeEngine in _build_engine_stack)
        self._scenario_language = "zh"
        try:
            from .scenario_loader import ScenarioLoader

            sl = ScenarioLoader(scenario)
            config = sl._load_toml()
            lang = config.get("display", {}).get("language", "zh")
            if lang in ("en", "zh"):
                self._scenario_language = lang
        except Exception:
            pass

        self._build_engine_stack(llm)

    def _build_engine_stack(self, llm=None):
        """Initialize deterministic engines, parsers, narration, and macro policy."""
        from .loader import resolve_knowledge_path

        knowledge_path = resolve_knowledge_path()
        self._knowledge_path = knowledge_path

        # Initialize all 7 engines
        self.map_engine = MapEngine()
        self.char_engine = CharacterEngine()
        from histrategy_engine.rules.interpreter import RuleInterpreter

        self.rules = RuleInterpreter(scenario=self.scenario)
        self.domestic_engine = DomesticEngine(rules=self.rules)
        from histrategy_engine.military.recruitment import RecruitmentRules, TerritoryRecruitmentRules

        self.military_engine = MilitaryEngine(
            territory_recruitment_rules=TerritoryRecruitmentRules.from_mapping(
                self.rules.get_constant("territory_recruitment")
            ),
            recruitment_rules=RecruitmentRules.from_mapping(self.rules.get_constant("recruitment")),
        )
        self.decision_engine = DecisionEngine()

        self.turn_controller = TurnController(
            map_engine=self.map_engine,
            char_engine=self.char_engine,
            domestic_engine=self.domestic_engine,
            military_engine=self.military_engine,
            decision_engine=self.decision_engine,
        )

        # History engine + RAG
        try:
            self.history_engine = HistoryEngine(knowledge_path)
        except Exception:
            self.history_engine = None

        # Narrative engine (LLM or offline)
        self.narrative_engine = None
        self.intent_parser = None
        self.command_validator = None

        # macro: quarterly policy simulation
        self._macro_parser = None
        self._macro_validator = None
        self._quarterly_engine = None
        self._macro_sim = None
        self._black_swan = None
        self._knowledge_base = None

        # Detect v3 early — needed before IntentParser init
        from ..engine.engine_switch import EngineMode, detect_engine_mode

        engine_mode = detect_engine_mode()
        self._use_v3 = engine_mode == EngineMode.V3

        if llm and llm.is_available:
            from ..llm.narrative import NarrativeEngine

            lang = getattr(self, "_scenario_language", "zh")
            self.narrative_engine = NarrativeEngine(llm, language=lang, scenario=self.scenario)

            # IntentParser: share main LLM unless explicitly overridden
            if self._use_v3:
                intent_model = os.environ.get("HISTRATEGY_INTENT_MODEL", "")
                try:
                    from ..llm.adapter import LLMAdapter as _LLM

                    if intent_model:
                        # Explicit override: create separate LLM with specified model
                        self._intent_llm = _LLM(model=intent_model)
                    else:
                        # Default: reuse main LLM (respects active provider)
                        self._intent_llm = llm
                except Exception:
                    self._intent_llm = llm
                if self._intent_llm is not llm and hasattr(self._intent_llm, "set_room_context"):
                    self._intent_llm.set_room_context(
                        getattr(llm, "current_room_id", None), getattr(llm, "current_quarter", 0),
                        self.scenario, lang=getattr(llm, "current_lang", "zh"),
                    )
                from ..parser.intent import IntentParser

                self.intent_parser = IntentParser(self._intent_llm, scenario=self.scenario)
            else:
                from ..parser.intent import IntentParser

                self.intent_parser = IntentParser(llm, scenario=self.scenario)

            from ..parser.validator import CommandValidator

            self.command_validator = CommandValidator(self.map_engine)
        else:
            # Offline mode: still have parser/validator (keyword-based)
            from ..parser.intent import IntentParser

            self.intent_parser = IntentParser(None, scenario=self.scenario)

            from ..parser.validator import CommandValidator

            self.command_validator = CommandValidator(self.map_engine)

        # ── macro: quarterly policy engine ──
        self._turn_summaries: list[dict] = []  # recent turn summaries for LLM context
        if self._use_v3 and llm and llm.is_available:
            from histrategy_engine.economy import QuarterlyEngine

            from ..engine.black_swan import BlackSwanInjector
            from ..engine.knowledge_layer import KnowledgeBase
            from ..engine.macro_policy_engine import MacroPolicyEngine
            from ..policy.policy_parser import PolicyParser
            from ..policy.policy_validator import PolicyValidator

            # PolicyParser uses the default LLM
            self._macro_parser = PolicyParser(getattr(self, "_intent_llm", llm), scenario=self.scenario)
            self._macro_validator = PolicyValidator()
            self._quarterly_engine = QuarterlyEngine(scenario=self.scenario)
            self._black_swan = BlackSwanInjector()

            # MacroPolicyEngine uses chat model for creative simulation.
            # Uses HISTRATEGY_MACRO_MODEL if set; otherwise inherits from parent LLM.
            macro_model_specified = os.environ.get("HISTRATEGY_MACRO_MODEL")
            try:
                from ..llm.adapter import LLMAdapter as _LLM
                from ..state.world_state import get_data_dir as _get_data_dir

                _room_dir = str(_get_data_dir())
                _macro_kwargs = {}
                _macro_kwargs["data_dir"] = _room_dir
                if macro_model_specified:
                    _macro_kwargs["model"] = macro_model_specified
                    # Inherit api_base/api_key from parent LLM by default.
                    # Only override if HISTRATEGY_MACRO_API_BASE/KEY are explicitly set.
                    _macro_api_base = os.environ.get("HISTRATEGY_MACRO_API_BASE", "")
                    _macro_api_key = os.environ.get("HISTRATEGY_MACRO_API_KEY", "")
                    if _macro_api_base:
                        _macro_kwargs["api_base"] = _macro_api_base
                    else:
                        _macro_kwargs["api_base"] = llm.api_base if llm and llm.api_base else None
                    if _macro_api_key:
                        _macro_kwargs["api_key"] = _macro_api_key
                    else:
                        _macro_kwargs["api_key"] = llm.api_key if llm and llm.api_key else None
                else:
                    _macro_kwargs["api_key"] = llm.api_key if llm and llm.api_key else None
                    _macro_kwargs["api_base"] = llm.api_base if llm and llm.api_base else None
                self._macro_llm = _LLM(**_macro_kwargs)
            except Exception:
                self._macro_llm = llm
            self._macro_sim = MacroPolicyEngine(self._macro_llm, scenario=self.scenario, lang=self._scenario_language)
            self._knowledge_base = KnowledgeBase()

            # Replace IntentParser with PolicyParser in macro mode
            self.intent_parser = None  # Not used in macro mode


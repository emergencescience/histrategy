from functools import cache
from pathlib import Path


@cache
def _load_prompt(filename: str, scenario: str = "three-kingdoms") -> str:
    """Load a required scenario-owned prompt without cross-era fallback."""
    import os

    if Path(scenario).name != scenario or scenario in {"", ".", ".."}:
        raise ValueError("Invalid scenario ID")
    if Path(filename).name != filename:
        raise ValueError("Invalid prompt filename")
    root = Path(os.environ.get("HISTRATEGY_SCENARIOS_DIR", Path(__file__).resolve().parents[2] / "scenarios"))
    if not root.is_dir():
        root = Path(__file__).resolve().parents[1] / "scenarios"
    path = root / scenario / "prompts" / filename
    return path.read_text(encoding="utf-8").strip()


ADVISOR_SYSTEM = _load_prompt("advisor.md")
ADVISOR_SYSTEM_EN = _load_prompt("advisor_en.md")
# ALIGNMENT_SYSTEM: deleted 2026-10-04 — histrategy/llm/alignment.py had zero
# production importers (only its own test). 非线性摩擦目前由 V3 macro 层模拟。
# 若恢复：模块与 prompts/alignment.md 必须一起恢复 —— load_prompt() 在 import
# 时执行，缺文件会 FileNotFoundError 让整个应用起不来。
GLOBAL_NARRATIVE_SYSTEM = _load_prompt("global_narrative.md")
GLOBAL_NARRATIVE_SYSTEM_EN = _load_prompt("global_narrative_en.md")
# NPC_INTERPRETER_SYSTEM: deleted 2026-10-04 — histrategy/llm/npc_interpreter.py
# had zero importers repo-wide (its only mention was an archived design doc),
# so the module and its prompt were removed. If a Tier-1 batch NPC interpreter is
# ever revived, restore both the module and this line **together** — load_prompt()
# runs at import time and raises FileNotFoundError if the .md is missing.
NPC_DECISION_SYSTEM = _load_prompt("npc_decision.md")
NPC_DECISION_SYSTEM_EN = _load_prompt("npc_decision_en.md")
INTENT_PARSE_SYSTEM = _load_prompt("intent_parse.md")
# MACRO_SIM_SYSTEM: deleted — use scenario-specific prompts only
# (e.g. scenarios/three-kingdoms/prompts/macro_simulator_zh.md)
# The macro_policy_engine loads from scenario dirs directly.
MACRO_SIM_SYSTEM = None
MACRO_SIM_SYSTEM_EN = None

# Dictionary of system prompt contents mapping to prompt names to detect in LLMAdapter and suppress verbose logs.
KNOWN_PROMPTS = {
    "ADVISOR_SYSTEM": ADVISOR_SYSTEM,
    "ADVISOR_SYSTEM_EN": ADVISOR_SYSTEM_EN,
    "GLOBAL_NARRATIVE_SYSTEM": GLOBAL_NARRATIVE_SYSTEM,
    "GLOBAL_NARRATIVE_SYSTEM_EN": GLOBAL_NARRATIVE_SYSTEM_EN,
    "NPC_DECISION_SYSTEM": NPC_DECISION_SYSTEM,
    "NPC_DECISION_SYSTEM_EN": NPC_DECISION_SYSTEM_EN,
    "INTENT_PARSE_SYSTEM": INTENT_PARSE_SYSTEM,
    "MACRO_SIM_SYSTEM": MACRO_SIM_SYSTEM,
}


def advisor_system(scenario: str, is_en: bool = False) -> str:
    if scenario == "three-kingdoms":
        return ADVISOR_SYSTEM_EN if is_en else ADVISOR_SYSTEM
    return _load_prompt("advisor_en.md" if is_en else "advisor.md", scenario)


def global_narrative_system(scenario: str, is_en: bool = False) -> str:
    if scenario == "three-kingdoms":
        return GLOBAL_NARRATIVE_SYSTEM_EN if is_en else GLOBAL_NARRATIVE_SYSTEM
    return _load_prompt("global_narrative_en.md" if is_en else "global_narrative.md", scenario)

"""
Intent Parser — converts player free-text into structured Command objects.

Uses a lightweight LLM call to parse natural language into game commands.
Supported command types: recruit, move, attack, develop, tax, train, spy,
trade, rest, appoint, dismiss, negotiate, research.

Keyword-based fallback when no LLM is available.
"""

from __future__ import annotations

import json
import logging
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from histrategy_engine.world import Command

    from histrategy.llm.adapter import LLMAdapter

_log = logging.getLogger("histrategy.parser")

# ── Territory param normalisation ───────────────────────────────────────────
# The LLM occasionally emits a single field holding several places, e.g.
# ``{'target_territory': 'hefei', 'source_territory': 'chaisang, danyang'}``.
# The engine expects one id per field; a comma string resolves to nothing, so
# the command is dropped (or, worse, executes with no source and raises no
# error). Collapse to one canonical id and LOG when it happens — silent
# multi-value collapse is how this survived unnoticed.
_TERRITORY_SPLIT_RE = re.compile(r"[,，、;；/／|]+")

_INTENT_COMMAND_TYPES = (
    "recruit",
    "move",
    "attack",
    "develop",
    "tax",
    "train",
    "spy",
    "trade",
    "rest",
    "appoint",
    "dismiss",
    "negotiate",
    "research",
    "defend",
    "military_posture",
    "enact_policy",
    "repeal_policy",
)


def _uses_v2_actions():
    from histrategy.engine.engine_switch import EngineMode, detect_engine_mode

    return detect_engine_mode() == EngineMode.V2


def _intent_orders_schema(catalog: TerritoryCatalog, *, v2: bool = False) -> dict:
    """Build the LLM-facing schema from the parser's supported command set."""
    city = territory_value_schema(catalog)
    amount = {"type": "integer", "minimum": 0}
    unit = {
        "type": "string",
        "description": "infantry, cavalry, archer, navy, all, or a comma-separated combination",
    }
    fields = {
        "recruit": ({"territory": city, "unit_type": unit, "amount": amount}, ("territory",)),
        "move": (
            {"destination": city, "source_territory": city, "amount": amount, "unit_type": unit},
            ("destination",),
        ),
        "attack": (
            {"target_territory": city, "source_territory": city, "amount": amount, "unit_type": unit,
             "mode": {"type": "string", "enum": ["assault", "siege"]}},
            ("target_territory",),
        ),
        "develop": ({"territory": city, "focus": {"type": "string", "description": "agriculture, commerce, military, reclamation, or fortification"}}, ()),
        "tax": ({"rate": {"type": "number", "minimum": 0, "maximum": 1}, "territory": city}, ("rate",)),
        "train": ({"territory": city}, ()),
        "spy": ({"target_faction": {"type": "string"}}, ("target_faction",)),
        "trade": (
            {"target_faction": {"type": "string"}, "resource": {"type": "string"}, "action": {"type": "string"}},
            ("target_faction",),
        ),
        "rest": ({}, ()),
        "appoint": ({"character": {"type": "string"}, "role": {"type": "string"}}, ("character",)),
        "dismiss": ({"character": {"type": "string"}}, ("character",)),
        "negotiate": (
            {"target_faction": {"type": "string"}, "action": {"type": "string"}, "proposal": {"type": "string"}},
            ("target_faction", "action"),
        ),
        "research": ({"tech": {"type": "string"}}, ("tech",)),
        "defend": ({"territory": city, "amount": amount, "unit_type": unit}, ()),
        "military_posture": (
            {"stance": {"type": "string", "enum": ["defensive", "offensive", "neutral"]}, "territory": city},
            ("stance",),
        ),
    }
    from histrategy_engine.policies import POLICY_ACTIONS, POLICY_CATALOG

    for action in POLICY_ACTIONS:
        fields[action] = ({"policy_id": {"type": "string", "enum": sorted(POLICY_CATALOG)}}, ("policy_id",))
    command_types = _INTENT_COMMAND_TYPES
    if v2:
        from histrategy_engine.actions import DIPLOMACY_ACTIONS, V2_ACTIONS

        fields["withdraw"] = (
            {"source_territory": city, "destination": city},
            ("source_territory",),
        )
        fields["conscript"] = ({"territory": city, "amount": amount, "unit_type": unit}, ("amount",))
        fields["disband"] = ({"territory": city, "amount": amount, "unit_type": unit}, ("amount",))
        fields["fortify"] = ({"territory": city, "amount": amount}, ("territory",))
        fields["negotiate"][0]["action"] = {"type": "string", "enum": sorted(DIPLOMACY_ACTIONS)}
        command_types = sorted(V2_ACTIONS)
    return build_orders_schema(
        catalog,
        {
            command_type: {"params": fields[command_type][0], "required": fields[command_type][1]}
            for command_type in command_types
        },
        schema_name="histrategy_intent_orders",
    )


# Attack verbs, longest first so rfind() lands on the real verb.
_ATTACK_KEYWORDS = (
    "围城", "围攻", "围困", "siege", "攻击", "进攻", "攻打", "讨伐", "出兵", "取", "夺取", "夺", "袭取", "袭",
    "征伐", "伐", "攻克", "攻取", "南征", "北伐", "西征", "东征", "征讨",
    "攻伐", "南下攻", "北上攻", "攻",
)

_ATTACK_VERBS = (
    "围城", "围攻", "围困", "siege", "攻击", "进攻", "攻打", "讨伐", "出兵", "夺取", "袭取", "攻克", "攻取",
    "南征", "北伐", "西征", "东征", "征讨", "攻伐", "南下攻", "北上攻", "攻",
)


# This deliberately narrow guard recognizes a complete, explicit imperative.
# General phrasing and strategic reasoning continue through the LLM.
_WITHDRAWAL_STATEMENT_BREAKS = str.maketrans("。；;.!！", "\n" * 6)
_CANCELLATION_PREFIXES = ("不再", "停止", "暂停", "放弃", "取消", "不要", "结束")
_CANCELLED_ATTACK_VERBS = ("攻打", "进攻", "攻击", "围攻", "围困", "攻城", "围城", "攻")
_WITHDRAWAL_ENGLISH_PREFIXES = ("stop attacking", "stop besieging", "withdraw from", "abandon the siege of")


def _strip_order_prefix(text: str) -> str:
    text = text.strip()
    for prefix in ("请", "我军"):
        if text.startswith(prefix):
            text = text.removeprefix(prefix).lstrip()
    return text


def _cancelled_action(text: str) -> str | None:
    """Return the action explicitly cancelled at the start of a clause."""
    text = _strip_order_prefix(text)
    for prefix in _CANCELLATION_PREFIXES:
        if text.startswith(prefix):
            return text.removeprefix(prefix).lstrip().removeprefix("继续").lstrip()
    return None


def _explicit_withdrawal_target(text: str) -> str | None:
    """Recognize a complete simple withdrawal phrase using bounded literal checks."""
    text = _strip_order_prefix(text)
    cancelled = _cancelled_action(text)
    if cancelled is not None:
        for verb in _CANCELLED_ATTACK_VERBS:
            if cancelled.startswith(verb):
                return cancelled.removeprefix(verb).strip()
        return None

    for verb in ("撤离", "撤出", "撤军离开"):
        if text.startswith(verb):
            return text.removeprefix(verb).strip()
    if text.startswith("从"):
        for suffix in ("撤军", "撤兵", "撤退"):
            if text.endswith(suffix):
                return text.removeprefix("从").removesuffix(suffix).strip()

    text = text.casefold()
    for prefix in _WITHDRAWAL_ENGLISH_PREFIXES:
        if text.startswith(prefix) and len(text) > len(prefix) and text[len(prefix)].isspace():
            return text.removeprefix(prefix).strip()
    return None


def _canonical_territory(
    token: str,
    known_ids: set[str] | None,
    catalog: TerritoryCatalog | None = None,
) -> str:
    """Map one token to a canonical territory id, or '' when unresolvable."""
    tok = token.strip()
    if not tok:
        return ""
    if catalog is not None:
        return catalog.resolve(tok) or ""
    mapped = TERRITORY_NAME_MAP.get(tok) or TERRITORY_NAME_MAP.get(tok.lower())
    if mapped:
        return mapped
    low = tok.lower()
    if known_ids is not None and low in known_ids:
        return low
    if known_ids is None and low.isascii() and re.fullmatch(r"[a-z_]+", low):
        return low
    return ""


def name_in_text(name: str, text: str) -> bool:
    """True when ``name`` occurs as a standalone token in ``text``.

    ASCII ids must match on word boundaries: shortcut matching let "ji" (蓟)
    match inside "lujiang" and "ye" (邺) inside "xinye", which silently produced
    ``source_territory='ji'`` for ordinary Chinese sentences after
    ``_resolve_names`` turned 庐江 into 庐江(lujiang).
    """
    if not name:
        return False
    if name.isascii():
        return re.search(rf"(?<![a-z0-9_]){re.escape(name)}(?![a-z0-9_])", text, re.I) is not None
    return name in text


def normalize_territory_params(
    commands: list,
    known_ids: set[str] | None = None,
    catalog: TerritoryCatalog | None = None,
) -> int:
    """Canonicalize exact aliases and collapse multi-valued territory params.

    Returns the number of fields that had to be split. Mutates command.params
    in place (Command.params is a plain dict). Unknown values are left for the
    ownership/map validator to reject; they are never guessed or redirected.
    """
    if catalog is None:
        catalog = load_territory_catalog(legacy_aliases=TERRITORY_NAME_MAP)
        if known_ids is not None:
            catalog = TerritoryCatalog(
                aliases={key: value for key, value in catalog.aliases.items() if value in known_ids},
                ambiguous=catalog.ambiguous,
            )
    fixed = 0
    for cmd in commands:
        params = getattr(cmd, "params", None)
        if not isinstance(params, dict) and isinstance(cmd, dict):
            params = cmd.get("params")
        if not isinstance(params, dict):
            continue
        for key in TERRITORY_PARAM_KEYS:
            raw = params.get(key)
            if not isinstance(raw, str) or not raw.strip():
                continue
            parts = [p for p in _TERRITORY_SPLIT_RE.split(raw) if p.strip()]
            if not parts:
                continue
            if len(parts) == 1:
                canonical = _canonical_territory(parts[0], known_ids, catalog)
                if canonical:
                    params[key] = canonical
                else:
                    _log.warning(
                        "[intent] %s=%r is not an exact territory name (command=%s)",
                        key,
                        raw,
                        getattr(cmd, "type", "?"),
                    )
                continue
            resolved_parts = [_canonical_territory(p, known_ids, catalog) for p in parts]
            resolved = next((c for c in resolved_parts if c), "")
            if resolved and all(resolved_parts):
                _log.warning(
                    "[intent] %s=%r holds %d places → collapsed to %r (command=%s)",
                    key,
                    raw,
                    len(parts),
                    resolved,
                    getattr(cmd, "type", "?"),
                )
                params[key] = resolved
                fixed += 1
            else:
                _log.warning(
                    "[intent] %s=%r holds %d places but not all resolve to territories "
                    "(command=%s) — left as-is for the validator to reject",
                    key,
                    raw,
                    len(parts),
                    getattr(cmd, "type", "?"),
                )
    return fixed


# ─── Name → ID mappings (canonical source: faction_slot.py) ─────
from histrategy.engine.faction_slot import (
    FACTION_NAME_MAP,
    TERRITORY_NAME_MAP,
)
from histrategy.llm.prompt_loader import INTENT_PARSE_SYSTEM
from histrategy.parser.territory_catalog import (
    TERRITORY_PARAM_KEYS,
    TerritoryCatalog,
    build_orders_schema,
    json_schema_response_format,
    load_territory_catalog,
    territory_value_schema,
)


def _load_intent_prompt(scenario: str | None = None) -> str:
    """Load scenario-specific intent parse prompt, falling back to default.

    Priority:
    1. scenarios/{scenario}/prompts/intent_parse.md
    2. Default INTENT_PARSE_SYSTEM
    """
    base = INTENT_PARSE_SYSTEM or ""
    if scenario and base:
        from pathlib import Path
        # Resolve relative to package root (3 dirs up from this file)
        repo_root = Path(__file__).resolve().parents[2]
        spath = repo_root / "scenarios" / scenario / "prompts" / "intent_parse.md"
        if spath.exists():
            with open(spath, encoding="utf-8") as f:
                scenario_prompt = f.read().strip()
            if scenario_prompt:
                return base + "\n\n---\n\n" + scenario_prompt
    return base


def _ensure_scenario_factions(scenario: str | None = None):
    """Lazily populate FACTION_NAME_MAP with scenario-specific faction names.

    The base FACTION_NAME_MAP only has Three Kingdoms factions (曹操→cao, etc.).
    Nanming/Rome etc. factions are loaded from scenarios/<id>/knowledge/factions.json.
    """
    if not scenario or getattr(_ensure_scenario_factions, "_loaded", None) == scenario:
        return
    _ensure_scenario_factions._loaded = scenario  # type: ignore[attr-defined]
    try:
        import json
        import logging
        from pathlib import Path

        repo_root = Path(__file__).resolve().parents[2]  # histrategy/ repo root
        ffile = repo_root / 'scenarios' / scenario / 'knowledge' / 'factions.json'
        if not ffile.exists():
            return
        with open(ffile) as f:
            factions = json.load(f)
        # factions.json can be a list or dict
        items = factions if isinstance(factions, list) else list(factions.values())
        for fac in items:
            fid = fac.get("id", "")
            name = fac.get("name", "")
            # Map both Chinese name and internal ID for keyword matching
            if name and name not in FACTION_NAME_MAP:
                FACTION_NAME_MAP[name] = fid
            if fid and fid not in FACTION_NAME_MAP:
                FACTION_NAME_MAP[fid] = fid
    except Exception as e:
        logging.getLogger("histrategy.parser").warning(
            "Failed to load scenario factions for %s: %s", scenario, e
        )


class IntentParser:
    """Parses player free-text into structured Command objects via LLM or keyword fallback."""

    def _build_state_context(self, ws, faction_id: str) -> str:
        """Build a concise game-state snapshot for the intent parse prompt.

        Injects live territory ownership and alliance relationships so the
        LLM can distinguish "your city" from "enemy city" and avoid
        parsing recruit/develop commands targeting territories the player
        does not control.
        """
        if ws is None:
            return ""

        from histrategy_engine.policies import policy_context

        from histrategy.engine.strategy_context import military_decision_context

        lines = [policy_context(ws, faction_id, self.scenario), military_decision_context(ws, faction_id)]
        if _uses_v2_actions():
            ownership = {tid: {"name": city.name, "owner_id": city.owner_id}
                         for tid, city in sorted(ws.territories.items())}
            factions = {fid: {"name": f.name, "active": f.is_active}
                        for fid, f in sorted(ws.factions.items())}
            actor = ws.factions.get(faction_id)
            lines.append("Current territory ownership (authoritative owner_id; independent of army locations):\n"
                         + json.dumps({"territories": ownership, "factions": factions,
                                       "allies": list(actor.allies) if actor else []}, ensure_ascii=False))
            return "\n".join(lines)

        # ── Player's territories ──
        player_faction = ws.factions.get(faction_id)
        if player_faction:
            player_territories = list(getattr(player_faction, "territories", []))
            if player_territories:
                named = []
                for tid in player_territories:
                    t = ws.territories.get(tid) if hasattr(ws, "territories") else None
                    name = getattr(t, "name", tid) if t else tid
                    pop = getattr(t, "population", "?") if t else "?"
                    named.append(f"{tid}({name}, pop={pop})")
                lines.append(f"## 你的领土（只能在这些城征兵/发展）\n{', '.join(named)}")
            else:
                lines.append("## 你的领土\n（无领地）")

            # ── Allies ──
            allies = list(getattr(player_faction, "allies", []))
            if allies:
                ally_names = []
                for aid in allies:
                    af = ws.factions.get(aid)
                    name = getattr(af, "name", aid) if af else aid
                    ally_names.append(f"{aid}({name})")
                lines.append(f"## 你的盟友\n{', '.join(ally_names)}")
            else:
                lines.append("## 你的盟友\n（无）")

        # ── All faction territories (for attack/move targets) ──
        lines.append("## 全势力领土分布")
        for fid, f in ws.factions.items():
            if not getattr(f, "is_active", True):
                continue
            f_terrs = list(getattr(f, "territories", []))
            if not f_terrs:
                continue
            named = []
            for tid in f_terrs:
                t = ws.territories.get(tid) if hasattr(ws, "territories") else None
                name = getattr(t, "name", tid) if t else tid
                named.append(f"{tid}({name})")
            lines.append(f"- {fid}({getattr(f, 'name', fid)}): {', '.join(named)}")

        return "\n".join(lines)

    def __init__(self, llm_adapter: LLMAdapter | None = None, scenario: str | None = None):
        self.llm = llm_adapter
        self.llm_available = llm_adapter is not None and llm_adapter.is_available
        self.scenario = scenario
        self._base_catalog = load_territory_catalog(scenario, legacy_aliases=TERRITORY_NAME_MAP)
        # Faction names retain their existing loader; territory aliases are
        # scenario-isolated in the catalog instead of mutating a global map.
        _ensure_scenario_factions(scenario)

    def _catalog_for(self, ws=None) -> TerritoryCatalog:
        if ws is None:
            return self._base_catalog
        return load_territory_catalog(self.scenario, ws, TERRITORY_NAME_MAP)

    def _territory_items(self) -> list[tuple[str, str]]:
        return [
            (name, territory_id)
            for territory_id, names in (self._base_catalog.names_by_id or {}).items()
            for name in names
        ]

    def requested_withdrawal_sources(self, text: str, faction_id: str, ws) -> list[str]:
        """Recognize explicit cancellation of a currently deployed hostile expedition."""
        if not _uses_v2_actions() or ws is None:
            return []
        faction = ws.factions.get(faction_id)
        if not faction:
            return []
        catalog = self._catalog_for(ws)
        occupied = {a.location for a in getattr(ws, "armies", {}).values()
                    if a.faction_id == faction_id and a.total_troops > 0}
        sources = set()
        # Commas may introduce a condition or qualification. Only enforce
        # independent statements whose entire remaining text resolves to a city.
        for statement in text.translate(_WITHDRAWAL_STATEMENT_BREAKS).splitlines():
            target = _explicit_withdrawal_target(statement)
            if not target:
                continue
            tid = catalog.resolve(target)
            if tid not in occupied or tid not in ws.territories:
                continue
            owner = ws.territories[tid].owner_id
            other = ws.factions.get(owner)
            if owner != faction_id and owner not in faction.allies and not (other and faction_id in other.allies):
                sources.add(tid)
        return sorted(sources)

    def parse(self, raw_text: str, faction_id: str, ws=None) -> list:
        """Parse natural language text into a list of Command objects.

        Args:
            raw_text: Player's free-text strategic decision
            faction_id: The player faction ID (e.g. "shu", "cao", "wu")

        Returns:
            List of Command objects (from histrategy_engine.world.Command).
            Unsupported or unparseable text yields an empty list.
        """

        text = raw_text.strip()
        if not text:
            return []

        # Pre-process: resolve territory and faction names
        resolved_text = self._resolve_names(text, faction_id)

        # Online semantic parsing is authoritative, including an empty decision.
        # A model failure must not turn a negated or hypothetical order into an
        # executable keyword guess. Keyword parsing is an offline-only facility.
        if self.llm_available and self.llm:
            try:
                commands = self._llm_parse(resolved_text, faction_id, ws)
            except Exception:
                _log.warning("Intent model failed; no commands accepted", exc_info=True)
                commands = []
        else:
            commands = self._keyword_parse(resolved_text, faction_id)

        # ── Normalise territory params BEFORE validation (P2) ──
        # A param like source_territory="chaisang, danyang" is unresolvable and
        # would otherwise pass straight through to the engine, which drops the
        # command or applies it with no source — silently.
        known_ids = set(getattr(ws, "territories", {}) or {}) if ws is not None else None
        collapsed = normalize_territory_params(commands, known_ids, self._catalog_for(ws))
        if collapsed:
            _log.info(
                "[intent] collapsed %d multi-valued territory param(s) for faction=%s",
                collapsed,
                faction_id,
            )

        if ws is not None:
            from histrategy_engine.world import Command

            withdrawals = self.requested_withdrawal_sources(text, faction_id, ws)
            for source in withdrawals:
                commands = [c for c in commands if not (
                    c.type in ("attack", "move") and
                    (c.params.get("target_territory") or c.params.get("destination")) == source
                )]
                if not any(c.type == "withdraw" and c.params.get("source_territory") == source for c in commands):
                    movement = next((c for c in commands if c.type == "move" and
                                     c.params.get("source_territory") == source), None)
                    params = {"source_territory": source}
                    if movement:
                        if movement.params.get("destination"):
                            params["destination"] = movement.params["destination"]
                        commands.remove(movement)
                    commands.insert(0, Command("withdraw", params, faction_id))

        # ── Post-parse validation: reject unknown or non-owned targets ──
        if ws is not None:
            commands = self._validate_territory_ownership(commands, ws, faction_id)

        return commands

    def _validate_territory_ownership(self, commands: list, ws, faction_id: str) -> list:
        """Reject unknown or unauthorized territory targets without rewriting intent."""
        # Each validation call has its own warnings, including an empty order set.
        self._validation_warnings = []
        if not commands:
            return commands

        player_faction = ws.factions.get(faction_id)
        if not player_faction:
            return commands

        owned_territories = ({tid for tid, city in ws.territories.items() if city.owner_id == faction_id}
                             if _uses_v2_actions() else set(getattr(player_faction, "territories", []) or []))

        import logging

        _log = logging.getLogger("histrategy.parser")
        _log.info(
            "[intent-validate] Checking %d commands for %s (owns: %s)",
            len(commands),
            faction_id,
            sorted(owned_territories),
        )

        from copy import deepcopy

        from histrategy_engine.policies import POLICY_ACTIONS, prepare_policies
        from histrategy_engine.world import Command

        policy_state = deepcopy(ws) if any(
            (c.get("type") if isinstance(c, dict) else c.type) in POLICY_ACTIONS for c in commands
        ) else None
        validated = []
        for cmd in commands:
            cmd_type = getattr(cmd, "type", "") if hasattr(cmd, "type") else cmd.get("type", "")
            if cmd_type in POLICY_ACTIONS:
                # Bind execution to the submitting faction, including cached commands.
                cmd = deepcopy(cmd)
                if isinstance(cmd, dict):
                    if "faction_id" in cmd:
                        cmd["faction_id"] = faction_id
                else:
                    cmd.faction_id = faction_id
                policy_params = cmd.params if hasattr(cmd, "params") else cmd.get("params", {})
                events = prepare_policies(policy_state, [Command(
                    type=cmd_type, params=policy_params, faction_id=faction_id,
                )], getattr(ws, "turn", 1))
                failure = next((e for e in events if e["status"] == "rejected"), None)
                if failure:
                    self._validation_warnings.append(
                        f"{cmd_type}: {failure['reason']} (policy_id={policy_params.get('policy_id')!r})"
                    )
                    continue
            tid = None
            if hasattr(cmd, "params"):
                tid = cmd.params.get("territory", "") or cmd.params.get("target_territory", "")
            elif isinstance(cmd, dict):
                tid = cmd.get("params", {}).get("territory", "") or cmd.get("params", {}).get("target_territory", "")

            params = getattr(cmd, "params", None)
            if not isinstance(params, dict) and isinstance(cmd, dict):
                params = cmd.get("params", {})
            if isinstance(params, dict):
                unknown = next(
                    (
                        (key, value)
                        for key in TERRITORY_PARAM_KEYS
                        if (value := params.get(key)) and (not isinstance(value, str) or value not in ws.territories)
                    ),
                    None,
                )
                if unknown:
                    key, value = unknown
                    warning = f"「{cmd_type}」的 {key}={value!r} 不在当前地图上，命令已作废"
                    self._validation_warnings.append(warning)
                    _log.warning("[intent] %s", warning)
                    continue

            # Domestic commands must target an actually owned territory. Never
            # silently substitute another city: that changes the player's order.
            territory_scoped_types = {
                "recruit", "develop", "train", "defend", "tax", "military_posture",
            }
            if cmd_type in territory_scoped_types and tid and tid not in owned_territories:
                warning = f"「{cmd_type} {tid}」的目标不属于你，命令已作废"
                self._validation_warnings.append(warning)
                _log.warning("[intent] %s", warning)
                continue

            # A campaign may start only from the player's own territory. An
            # explicit foreign source must not be replaced by an arbitrary army.
            if isinstance(params, dict):
                source = params.get("source_territory") or params.get("from_territory")
                allow_local_source = cmd_type in ("move", "withdraw") or (cmd_type == "attack" and source == params.get("target_territory"))
                own_army_at_source = allow_local_source and any(
                    army.faction_id == faction_id and army.location == source and army.total_troops > 0
                    for army in getattr(ws, "armies", {}).values()
                )
                if cmd_type == "withdraw" and not own_army_at_source:
                    self._validation_warnings.append(f"withdraw: no troops at {source}")
                    continue
                if cmd_type == "withdraw" and params.get("destination"):
                    destination = params["destination"]
                    owner = ws.territories[destination].owner_id
                    other = ws.factions.get(owner)
                    if (destination == source or (owner != faction_id and owner not in getattr(player_faction, "allies", [])
                            and (not other or faction_id not in getattr(other, "allies", [])))):
                        self._validation_warnings.append(f"withdraw: unsafe destination {destination}")
                        continue
                if source and source not in owned_territories and not own_army_at_source:
                    warning = f"「{cmd_type}」的出发地 {source} 不属于你，命令已作废"
                    self._validation_warnings.append(warning)
                    _log.warning("[intent] %s", warning)
                    continue

            # ── P1-1: attack/move 目标必须是地图上存在的城，且不能是自己的城 ──
            # H38c 幻影战场根因修复：此前只打 [目标不存在] 注释不拦截，命令继续流入
            # macro-sim LLM，LLM 为地图外地点（菲律宾/吕宋/苏禄/婆罗洲/马鲁古等）
            # 编造 attack_win + territory_captured 战斗，叙事照播而玩家从未被警告。
            # 现在：直接丢弃无效命令 + 收集警告回显给玩家。
            if cmd_type in ("attack", "move"):
                atk_tid = None
                if hasattr(cmd, "params"):
                    atk_tid = (
                        cmd.params.get("target_territory")
                        or cmd.params.get("destination")
                        or cmd.params.get("territory", "")
                    )
                elif isinstance(cmd, dict):
                    p = cmd.get("params", {}) or {}
                    atk_tid = p.get("target_territory") or p.get("destination") or p.get("territory", "")
                if atk_tid:
                    if atk_tid not in ws.territories:
                        self._validation_warnings.append(
                            f"「{cmd_type} {atk_tid}」的目标不在当前地图上（如菲律宾/吕宋/苏禄/婆罗洲/马鲁古等地图外地点），命令已作废"
                        )
                        _log.warning(
                            "[intent] %s 目标 %s 不存在于地图，命令已丢弃",
                            cmd_type,
                            atk_tid,
                        )
                        continue  # H38c: DROP the invalid command
                    elif cmd_type == "attack" and atk_tid in owned_territories:
                        self._validation_warnings.append(f"「攻击 {atk_tid}」是己方领地，攻击令已作废")
                        _log.warning(
                            "[intent] attack 目标 %s 是 %s 自己的领地，命令已丢弃",
                            atk_tid,
                            faction_id,
                        )
                        continue  # H38c: DROP the invalid command

            validated.append(cmd)

        return validated

    def revalidate(
        self,
        commands: list,
        faction_id: str,
        world_state,
        *,
        catalog=None,
    ) -> list:
        """Recheck cached or pre-parsed commands against the current live map.

        Cached parsing avoids another LLM call, not map and ownership checks.
        This method deliberately does not invoke the keyword or LLM parser.
        """
        known_ids = set(getattr(world_state, "territories", {}) or {})
        normalize_territory_params(commands, known_ids, catalog or self._catalog_for(world_state))
        return self._validate_territory_ownership(commands, world_state, faction_id)

    def _llm_parse(self, text: str, faction_id: str, ws=None) -> list:
        """Use LLM to parse text into commands.

        Empty commands are a valid semantic decision, not a reason to invent
        an action. Transport/format errors remain distinguishable in the logs.
        """

        user_msg = f"## 玩家势力\nfaction_id: {faction_id}\n\n## 玩家指令\n{text}\n\n请解析以上文本为结构化命令。"

        # Build scenario-aware system prompt with territory/faction IDs
        system_prompt = _load_intent_prompt(self.scenario)
        system_prompt += (
            "\n\nExtract only actions the player explicitly requests to execute now. "
            "Do not translate negated, quoted, hypothetical, questioned, or future conditional actions "
            "into new orders. Do not invent orders to fill the response. "
            'Return {"commands": []} when there is no executable action. '
            "Council advice becomes an order only after player confirmation."
        )

        if _uses_v2_actions():
            from histrategy.engine.strategy_context import V2_WITHDRAWAL_CONTRACT

            system_prompt += "\n" + V2_WITHDRAWAL_CONTRACT

        # Inject live game state context: territories, alliances
        state_ctx = self._build_state_context(ws, faction_id)
        if state_ctx:
            system_prompt += "\n\n" + state_ctx

        # The schema carries the authoritative alias enum. Keep a compact
        # scenario-only reference in the prompt for semantic disambiguation,
        # never aliases imported from another scenario's global legacy map.
        catalog = self._catalog_for(ws)
        if catalog.ids:
            _refs = [f"{territory_id}({'/'.join(catalog.names_for(territory_id))})" for territory_id in catalog.ids]
            system_prompt += (
                "\n\n## 当前可用领土ID\n"
                "（括号内 = 该领地的合法名称；输出必须使用 Schema enum 中的精确值，"
                "服务端会将城市别名转换为 canonical territory ID）\n" + ", ".join(_refs)
            )

        # Inject faction map
        faction_refs = []
        for name, fid in sorted(FACTION_NAME_MAP.items(), key=lambda x: -len(x[0])):
            if len(name) > 1 and name != fid:
                faction_refs.append(f"{fid}({name})")
        if faction_refs:
            system_prompt += f"\n\n## 当前势力ID\n{', '.join(faction_refs)}"

        # LLM call helper (first attempt + optional retry)
        def _do_llm_call(prompt_override: str | None = None) -> dict:
            msg_body = prompt_override if prompt_override else user_msg
            msgs = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": msg_body},
            ]
            try:
                result = self.llm.chat_structured(
                    msgs,
                    response_format=json_schema_response_format(
                        "histrategy_intent_orders",
                        _intent_orders_schema(catalog, v2=_uses_v2_actions()),
                    ),
                    temperature=0.1,
                    max_tokens=4096,
                    metadata={"category": "intent_parse", "faction_id": faction_id},
                )
                return result
            except Exception:
                try:
                    result = self.llm.chat(
                        msgs,
                        temperature=0.1,
                        max_tokens=4096,
                        metadata={"category": "intent_parse", "faction_id": faction_id},
                    )
                    return self._extract_json(result)
                except Exception:
                    return {}

        result = _do_llm_call()
        if not isinstance(result, dict) or not isinstance(result.get("commands"), list):
            raise ValueError("Intent response must contain a commands array")
        commands_data = result["commands"]

        commands: list[Command] = []
        for cmd_data in commands_data:
            cmd = self._build_command(cmd_data, faction_id)
            if cmd:
                commands.append(cmd)

        _log.info("Intent model accepted %d commands for faction=%s", len(commands), faction_id)

        return commands

    def _keyword_parse(self, text: str, faction_id: str) -> list:
        """Keyword-based fallback parser when no LLM available.

        Splits multi-clause text on ；。, then parses each segment
        independently to handle complex multi-step commands.
        """

        # Split on sentence/clause delimiters and parse each segment
        # Include ， (full-width comma U+FF0C) which is the standard Chinese delimiter
        segments = re.split(r"[；。；,，]\s*", text)
        segments = [s.strip() for s in segments if s.strip()]

        # If no delimiters found, parse the whole text as one segment
        if not segments:
            segments = [text]

        commands: list[Command] = []

        for segment in segments:
            segment_commands = self._parse_single_segment(segment, faction_id)
            commands.extend(segment_commands)

        return commands

    def _parse_single_segment(self, text: str, faction_id: str) -> list:
        """Parse a single clause/segment into commands via keyword matching."""
        from histrategy_engine.world import Command

        commands: list[Command] = []
        text_lower = text.lower()

        if _uses_v2_actions():
            cancelled = _cancelled_action(text)
            if (_explicit_withdrawal_target(text) is not None
                    or cancelled is not None and cancelled.startswith(("攻", "进攻", "攻击", "围", "建设", "发展"))):
                # Explicit active withdrawals are resolved against the live world in parse().
                return []

        # ── military_posture (全局军事姿态) — 否定词/防守词 → defensive ──
        _negation = any(kw in text_lower for kw in ("不许", "不要", "禁止", "严禁", "不得", "切勿", "避免", "绝不"))
        _defensive_stance = any(kw in text_lower for kw in ("死守", "坚守", "固守", "收缩", "据城", "不出城", "不出战", "绝不出", "防守不出"))
        _military_verb = any(kw in text_lower for kw in ("野战", "出城", "出击", "进攻", "出战", "出战迎"))
        if _defensive_stance or (_negation and _military_verb):
            commands.append(
                Command(
                    type="military_posture",
                    params={"stance": "defensive"},
                    faction_id=faction_id,
                    notes="防守姿态：不出城野战，据城死守",
                )
            )

        # Detect command types via keywords
        # Recruit
        if any(kw in text_lower for kw in ("招兵", "募兵", "征兵", "招募", "扩军", "征募", "招安", "招降", "练兵", "练水军", "操练", "恢复兵力", "重整旗鼓", "补充兵员", "扩充兵力", "补充兵力", "招兵买马")):
            tid = self._extract_territory(text) or ""
            amount = self._extract_number(text) or 500
            unit_type = self._extract_unit_type(text)
            # Allow faction-wide recruit (no territory needed).
            # Territory ownership validation in parse() rejects unowned targets.
            commands.append(
                Command(
                    type="recruit",
                    params={"territory": tid, "unit_type": unit_type, "amount": amount} if tid else {"unit_type": unit_type, "amount": amount},
                    faction_id=faction_id,
                )
            )

        # Construction is a development order, distinct from troop deployment.
        fortify = any(kw in text_lower for kw in ("城防", "城墙", "修城", "筑城", "工事", "fortif"))
        # Develop
        if fortify or any(kw in text_lower for kw in ("发展", "开发", "建设", "屯田", "务农", "农耕", "重农", "兴农", "开垦", "垦荒", "reclaim")):
            tid = self._extract_territory(text) or ""
            params = {"territory": tid} if tid else {}
            if fortify:
                params["focus"] = "fortification"
            elif tid and any(keyword in text_lower for keyword in ("开垦", "垦荒", "reclaim")):
                params["focus"] = "reclamation"
            # Allow faction-wide develop (no territory needed — e.g. "推行屯田制")
            commands.append(
                Command(
                    type="develop",
                    params=params,
                    faction_id=faction_id,
                    notes="全域发展" if not tid else "",
                )
            )

        # Attack
        # H36p: Guard — don't generate attack when segment is a diplomatic request
        # 「请X派兵进攻Y」means "ask X to attack Y", NOT "I attack X"
        _is_diplomatic = any(
            kw in text_lower for kw in ("派遣", "使者", "盟约", "互不侵犯", "请求", "请", "求援", "协防")
        )
        if not _is_diplomatic and any(kw in text_lower for kw in _ATTACK_KEYWORDS):
            # Prefer the place AFTER the verb: "自庐江出兵两万，攻寿春" names 合肥
            # second, and taking the first match sent the army to the staging city.
            _tail_target = self._extract_territory_after_verb(text, _ATTACK_KEYWORDS)
            _faction_target = self._extract_target_faction(text, exclude_fid=faction_id)
            if _tail_target:
                target = _tail_target
            elif _faction_target:
                target = _faction_target
            elif any(v in text for v in _ATTACK_KEYWORDS):
                # Verb present but no place after it → this clause is staging
                # ("自庐江出兵两万"), not an order. Emitting an attack here fired
                # a second, wrong attack at the staging city.
                target = ""
            else:
                target = self._extract_territory(text) or ""
            if target:
                params = {"target_territory": target}
                if any(kw in text_lower for kw in ("围城", "围攻", "围困", "siege")):
                    params["mode"] = "siege"

                # Extract source territory if another territory is mentioned
                mentioned = []
                for name, tid in self._territory_items():
                    if len(name) > 1 and name_in_text(name, text) and tid not in mentioned:
                        mentioned.append(tid)
                if len(mentioned) > 1:
                    for tid in mentioned:
                        if tid != target:
                            params["source_territory"] = tid
                            break

                if any(c.isdigit() or c in "一二三四五六七八九十" for c in text):
                    params["amount"] = self._extract_number(text)

                if any(kw in text for kw in ("骑兵", "马", "骑", "弓", "弩", "水", "步")):
                    params["unit_type"] = self._extract_unit_type(text)

                commands.append(
                    Command(
                        type="attack",
                        params=params,
                        faction_id=faction_id,
                    )
                )

        # Move (includes 北上, 南下, 东进, 西征, 回师)
        # Guard: skip move if text also contains attack keywords (北上取X = attack, not move)
        _has_attack_kw = any(kw in text_lower for kw in ("围城", "围攻", "围困", "siege", "攻击", "进攻", "攻打", "讨伐", "出兵", "取", "夺取", "夺", "袭取", "袭", "征伐", "伐", "攻克", "攻取", "南征", "北伐", "西征", "东征", "征讨", "攻伐", "南下攻", "北上攻"))
        if not _has_attack_kw and any(kw in text_lower for kw in ("移动", "行军", "调兵", "移师", "北上", "南下", "东进", "西征", "回师", "进发", "开赴", "支援", "增援", "驰援")):
            dest = self._extract_territory(text) or ""
            if dest:
                params = {"destination": dest}

                # Extract source territory if another territory is mentioned
                mentioned = []
                for name, tid in self._territory_items():
                    if len(name) > 1 and name_in_text(name, text) and tid not in mentioned:
                        mentioned.append(tid)
                if len(mentioned) > 1:
                    for tid in mentioned:
                        if tid != dest:
                            params["source_territory"] = tid
                            break

                if any(c.isdigit() or c in "一二三四五六七八九十" for c in text):
                    params["amount"] = self._extract_number(text)

                if any(kw in text for kw in ("骑兵", "马", "骑", "弓", "弩", "水", "步")):
                    params["unit_type"] = self._extract_unit_type(text)

                commands.append(
                    Command(
                        type="move",
                        params=params,
                        faction_id=faction_id,
                    )
                )

        # Tax
        if any(kw in text_lower for kw in ("税率", "赋税", "征税", "加税", "减税")):
            rate = self._extract_tax_rate(text)
            commands.append(
                Command(
                    type="tax",
                    params={"rate": rate},
                    faction_id=faction_id,
                )
            )

        # Train
        if any(kw in text_lower for kw in ("训练", "操练", "练兵")):
            tid = self._extract_territory(text) or ""
            if tid:
                commands.append(
                    Command(
                        type="train",
                        params={"territory": tid},
                        faction_id=faction_id,
                    )
                )

        # Defend
        if not fortify and any(kw in text_lower for kw in ("防守", "布防", "防御", "戒备", "镇守", "驻防", "保卫", "设防", "加固")):
            tid = self._extract_territory(text) or ""
            if tid:
                params = {"territory": tid}

                if any(c.isdigit() or c in "一二三四五六七八九十" for c in text):
                    params["amount"] = self._extract_number(text)

                if any(kw in text for kw in ("骑兵", "马", "骑", "弓", "弩", "水", "步")):
                    params["unit_type"] = self._extract_unit_type(text)

                commands.append(
                    Command(
                        type="defend",
                        params=params,
                        faction_id=faction_id,
                        notes=f"防御指令: 在{tid}部署防守兵力",
                    )
                )

        # Negotiate
        if any(kw in text_lower for kw in ("联盟", "结盟", "外交", "谈判", "同盟", "遣使", "修好", "归顺", "招安", "诏安", "断交", "决裂", "破盟", "毁约", "劝降", "传檄", "招降", "招抚", "纳降", "诱降")):
            target = self._extract_target_faction(text, exclude_fid=faction_id) or ""
            if target:
                # Detect action: break vs form alliance
                break_kw = ("断交", "决裂", "破盟", "毁约")
                action = "break_alliance" if any(kw in text_lower for kw in break_kw) else "form_alliance"
                commands.append(
                    Command(
                        type="negotiate",
                        params={"target_faction": target, "action": action, "proposal": text[:200]},
                        faction_id=faction_id,
                    )
                )

        # Spy (includes "策反", "密探", "探虚实")
        if any(kw in text_lower for kw in ("细作", "间谍", "侦查", "情报", "策反", "探虚实", "探", "密探", "窥")):
            target = self._extract_target_faction(text, exclude_fid=faction_id) or ""
            if target:
                commands.append(
                    Command(
                        type="spy",
                        params={"target_faction": target},
                        faction_id=faction_id,
                    )
                )

        # Rest (includes "养精蓄锐", "休养生息")
        if any(kw in text_lower for kw in ("休整", "休息", "修整", "养精蓄锐", "休养生息", "休养", "偃旗息鼓")):
            commands.append(
                Command(
                    type="rest",
                    params={},
                    faction_id=faction_id,
                )
            )

        # Blockade / naval strangle (mapped to defend + notes)
        if any(kw in text_lower for kw in ("封锁", "断绝", "截断", "绝其", "锁断")):
            tid = self._extract_territory(text) or ""
            commands.append(
                Command(
                    type="defend",
                    params={"territory": tid} if tid else {},
                    faction_id=faction_id,
                    notes="封锁/断绝指令: " + (tid if tid else "交通要道"),
                )
            )

        # Amphibious landing (mapped to move)
        if any(kw in text_lower for kw in ("登陆", "抢滩", "渡海", "叩关")):
            tid = self._extract_territory(text) or ""
            if tid:
                amount = self._extract_number(text) if any(c.isdigit() for c in text) else 0
                params: dict = {"destination": tid}
                if amount:
                    params["amount"] = amount
                commands.append(
                    Command(
                        type="move",
                        params=params,
                        faction_id=faction_id,
                        notes=f"两栖登陆: 目标{tid}",
                    )
                )

        # Logistics / supply (mapped to trade)
        if any(kw in text_lower for kw in ("运粮", "补给", "粮道", "供给")):
            tid = self._extract_territory(text) or ""
            commands.append(
                Command(
                    type="trade",
                    params={"resource": "food", "territory": tid} if tid else {"resource": "food"},
                    faction_id=faction_id,
                    notes="后勤补给指令",
                )
            )

        # Purchasing / importing weapons (东洋买火器, 采购洋枪, etc.)
        if any(kw in text_lower for kw in ("火器", "洋枪", "洋炮", "燧发枪", "红衣大炮",
                                             "采购", "购买", "进口", "买", "购置")):
            tid = self._extract_territory(text) or ""
            weapon_type = "arquebus"
            if "炮" in text:
                weapon_type = "cannon"
            commands.append(
                Command(
                    type="trade",
                    params={"resource": weapon_type, "action": "import",
                            "territory": tid} if tid else {"resource": weapon_type, "action": "import"},
                    faction_id=faction_id,
                    notes="武器进口指令",
                )
            )

        return commands

    # ── Helpers ──────────────────────────────────────────────────

    def _resolve_names(self, text: str, faction_id: str) -> str:
        """Replace known names with their IDs for LLM parsing.

        Only replaces bare names (e.g. '刘备' → '刘备(shu)'), NOT already-resolved
        names (e.g. '刘备(shu)' stays as-is). This prevents double-resolution.

        When a name(id) pattern is detected, BOTH the name and the bare id are
        marked as resolved — so '刘备(shu)' prevents re-resolution of both
        '刘备' and standalone 'shu'.
        """
        result = text

        # Phase 1: detect which names are already resolved.
        # When we find '刘备(shu)', mark both '刘备' AND 'shu' as resolved.
        already_resolved: set[str] = set()
        for name, tid in self._territory_items():
            if len(name) > 1 and f"{name}({tid})" in result:
                already_resolved.add(name)
                already_resolved.add(tid)  # also mark the bare id as resolved
        for name, fid in FACTION_NAME_MAP.items():
            if len(name) > 1 and f"{name}({fid})" in result:
                already_resolved.add(name)
                already_resolved.add(fid)  # also mark the bare id as resolved

        # Phase 2: replace only unresolved names.
        # After each replacement, mark the inserted ID as resolved to prevent
        # newly-inserted IDs from being re-resolved in subsequent iterations.
        replacements = {
            name: tid
            for name, tid in self._territory_items()
            if len(name) > 1 and name != tid and name not in already_resolved
        }
        if replacements:
            # Replace in one pass so a shorter alias cannot match inside the
            # display text of a longer alias that was just expanded.
            pattern = re.compile("|".join(
                re.escape(name)
                for name in sorted(replacements, key=len, reverse=True)
            ))
            result = pattern.sub(
                lambda match: f"{match.group(0)}({replacements[match.group(0)]})",
                result,
            )

        for name, fid in FACTION_NAME_MAP.items():
            if len(name) <= 1 or name in already_resolved:
                continue
            result = result.replace(name, f"{name}({fid})")
            already_resolved.add(fid)  # prevent re-resolution of inserted ID

        return result

    def _build_command(self, cmd_data: dict, faction_id: str):
        """Build a Command from parsed JSON data, with validation."""
        from histrategy_engine.world import Command

        cmd_type = cmd_data.get("type", "").strip().lower()
        params = cmd_data.get("params", {})
        if _uses_v2_actions():
            from histrategy_engine.actions import validate_v2_action_type

            if not isinstance(params, dict) or validate_v2_action_type(cmd_type, params):
                return None
        elif cmd_type not in _INTENT_COMMAND_TYPES:
            return None
        if not isinstance(params, dict):
            params = {}

        notes = cmd_data.get("notes", "")
        if not isinstance(notes, str):
            notes = str(notes)

        return Command(
            type=cmd_type,
            params=params,
            faction_id=faction_id,
            notes=notes,
        )

    def _extract_territory(self, text: str) -> str | None:
        """Extract territory ID from text using name map.

        Sorted by name length descending to prefer longest match
        (e.g. 'xinye' over 'ye', 'changsha' over 'sha').
        """
        sorted_names = sorted(self._territory_items(), key=lambda x: -len(x[0]))
        for name, tid in sorted_names:
            if name_in_text(name, text):
                return tid
        return None

    def _extract_territory_after_verb(self, text: str, verbs: tuple[str, ...]) -> str | None:
        """Territory named *after* the last attack verb — the usual target.

        ``_extract_territory`` returns the first place mentioned anywhere, so
        "自庐江出兵两万，攻寿春" resolved the target to 庐江 (the staging city).
        Looking past the last verb fixes the source/target inversion that made
        orders land on the wrong city.
        """
        idx = max((text.rfind(v) for v in verbs), default=-1)
        if idx < 0:
            return None
        tail = text[idx:]
        best: tuple[int, int, str] | None = None
        for name, tid in self._territory_items():
            if len(name) <= 1:
                continue
            if name.isascii():
                m = re.search(rf"(?<![a-z0-9_]){re.escape(name)}(?![a-z0-9_])", tail, re.I)
                pos = m.start() if m else -1
            else:
                pos = tail.find(name)
            if pos < 0:
                continue
            cand = (pos, -len(name), tid)
            if best is None or cand < best:
                best = cand
        return best[2] if best else None

    def _extract_target_faction(self, text: str, exclude_fid: str = "") -> str | None:
        """Extract faction ID from text, excluding the given faction_id (self)."""
        for name, fid in FACTION_NAME_MAP.items():
            if name in text and fid != exclude_fid:
                return fid
        return None

    def _extract_number(self, text: str) -> int:
        """Extract a numeric amount from text.

        Handles:
        - Arabic digits: "5万" → 50000, "300" → 300
        - Simple Chinese: "三千" → 3000, "五百" → 500
        - Special "两": "两万" → 20000, "两千" → 2000
        - Multi-character: "三十五万" → 350000, "十二万" → 120000
        """
        # Chinese numerals (including 两 for 2 and 百 for 100)
        cn_nums = {
            "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
            "六": 6, "七": 7, "八": 8, "九": 9, "十": 10, "百": 100,
        }
        # Match Arabic digits optionally followed by magnitude: "5万" → 50000, "1千" → 1000, "300" → 300
        match = re.search(r"(\d+)\s*([万千百])?", text)
        if match:
            num = int(match.group(1))
            mag = match.group(2)
            if mag == "万":
                num *= 10000
            elif mag == "千":
                num *= 1000
            elif mag == "百":
                num *= 100
            return num
        # Multi-character Chinese: "三十五万" → 350000, "十二万" → 120000, "两千" → 2000
        # Pattern: optional tens digit + optional unit digit + magnitude
        # [一两二三四五六七八九]?十 matches: 三十, 二十, or bare 十 (for 十二/十五 etc.)
        match_cn = re.search(
            r"([一两二三四五六七八九]?十)?([一两二三四五六七八九])?([万千百])",
            text,
        )
        if match_cn:
            tens = match_cn.group(1)  # e.g. "三十" or None
            ones = match_cn.group(2)  # e.g. "五" or None
            unit = match_cn.group(3)  # e.g. "万"

            value = 0
            if tens:
                # "三十" → 30, bare "十" → 10 (十二=12, 十五=15)
                if tens == "十":
                    value = 10
                else:
                    tens_digit = cn_nums.get(tens[0], 1)
                    value += tens_digit * 10
            if ones:
                value += cn_nums.get(ones, 0)

            if value == 0:
                value = 1  # bare magnitude with no digits: "万" → 10000

            if unit == "万":
                return value * 10000
            elif unit == "千":
                return value * 1000
            elif unit == "百":
                return value * 100

        # Simple Chinese: "三千" → 3000, "五百" → 500, "五万" → 50000
        match_cn = re.search(r"([一两二三四五六七八九十])([万千百十])", text)
        if match_cn:
            digit = cn_nums.get(match_cn.group(1), 1)
            unit = match_cn.group(2)
            if unit == "万":
                return digit * 10000
            elif unit == "千":
                return digit * 1000
            elif unit == "百":
                return digit * 100
            elif unit == "十":
                return digit * 10
        return 500

    def _extract_unit_type(self, text: str) -> str:
        """Extract unit type from text."""
        if any(kw in text for kw in ("骑兵", "马", "骑")):
            return "cavalry"
        if any(kw in text for kw in ("弓箭", "弩", "弓兵", "射手")):
            return "archer"
        if any(kw in text for kw in ("水军", "水师", "船", "舟")):
            return "navy"
        return "infantry"

    def _extract_tax_rate(self, text: str) -> float:
        """Extract tax rate from text.

        区间与校验器/执行器统一为 [0.05, 0.6]（旧值 [0.1, 0.5] 会把玩家说的
        "减税到 8%" 静默改成 10%，属于"玩家说了、系统偷偷改了"的一类问题）。
        """
        match = re.search(r"(\d+)\s*[%％]", text)
        if match:
            rate = int(match.group(1)) / 100.0
            return max(0.05, min(0.6, rate))
        # "加税" → 0.4, "减税" → 0.2
        if "加" in text:
            return 0.4
        if "减" in text:
            return 0.2
        return 0.3

    def _extract_json(self, text: str) -> dict:
        """Extract JSON from LLM text response."""
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
        match = re.search(r"```(?:json)?\s*\n?({.*?})\n?\s*```", text, re.DOTALL)
        if match:
            return json.loads(match.group(1))
        match = re.search(r"(\{.*\})", text, re.DOTALL)
        if match:
            return json.loads(match.group(1))
        return {}

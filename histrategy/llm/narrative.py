"""
Narrative Engine — read-only LLM narrative generation for 三國志略 v2.

Consumes physics engine output (TurnResult) and produces 文白相间
(classical/vernacular hybrid) historical chronicle text. Never modifies game state.

Offline fallback returns deterministic text when no LLM key is available.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from histrategy_engine.world import TurnResult, WorldState

    from .adapter import LLMAdapter

from ..engine.settlement_receipt import render_receipt_section
from .narrative_context import build_global_narrative_prompt, narrative_season_label

# ─── Narrative generation prompt (read-only, no state mutation) ──

# Prompts are now loaded from external files via .prompt_loader



class NarrativeEngine:
    """Read-only narrative generator for the histrategy v2 physics engine.

    Produces historical chronicle text from engine output
    without modifying game state.

    Offline fallback generates deterministic text when no LLM key is available.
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

    def _get_global_narrative_system_prompt(self, is_en: bool = False) -> str:
        """Load the global narrative system prompt, preferring a scenario-specific one."""
        from .prompt_loader import GLOBAL_NARRATIVE_SYSTEM, GLOBAL_NARRATIVE_SYSTEM_EN

        scenario = self._scenario
        if scenario:
            candidates = []
            if is_en:
                candidates = [
                    Path(f"scenarios/{scenario}/prompts/global_narrative_en.md"),
                    Path(f"scenarios/{scenario}/prompts/global_narrative.md"),
                ]
            else:
                candidates = [
                    Path(f"scenarios/{scenario}/prompts/global_narrative.md"),
                ]
            for p in candidates:
                if p.is_file():
                    return p.read_text(encoding="utf-8")

        if is_en:
            return GLOBAL_NARRATIVE_SYSTEM_EN if GLOBAL_NARRATIVE_SYSTEM_EN else GLOBAL_NARRATIVE_SYSTEM
        return GLOBAL_NARRATIVE_SYSTEM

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
        """Generate a single global narrative covering ALL factions for the quarter.

        year/season: optional OVERRIDES for the PROCESSED quarter. Without them
        the narrative uses ws.year/ws.season — which are POST-advance after the
        TurnController runs (H39c), causing the era line to be one season ahead
        of what the baseline actually simulated.
        """
        receipt_section = render_receipt_section(settlement_receipt, ws, is_en=self._language == "en")
        if not self.llm_available or not self.llm:
            return "\n\n".join(
                part
                for part in (
                    receipt_section,
                    self._offline_global_narrative(ws, faction_decisions, year=year, season=season, receipt=settlement_receipt),
                )
                if part
            )

        is_en = self._language == "en"
        system_prompt = self._get_global_narrative_system_prompt(is_en)

        user_prompt = build_global_narrative_prompt(
            ws, faction_decisions, baseline, settlement_receipt,
            scenario=scenario, year=year, season=season, history_events=history_events,
            is_en=is_en,
        )

        try:
            result = self.llm.chat(
                [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
                temperature=0.7,
                max_tokens=3072,
                metadata={
                    "category": "global_narrative",
                    "room_id": room_id,
                    "scenario": scenario,
                },
            )
            prose = result.strip()
            return "\n\n".join(part for part in (receipt_section, prose) if part)
        except Exception:
            return "\n\n".join(
                part
                for part in (
                    receipt_section,
                    self._offline_global_narrative(ws, faction_decisions, year=year, season=season, receipt=settlement_receipt),
                )
                if part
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
        """Stream global narrative via SSE, yielding chunks as they arrive.

        Yields each text chunk. On LLM failure, yields the offline fallback
        as a single chunk.

        year/season: optional PROCESSED-quarter overrides (H39c) — see
        generate_global_narrative.
        """
        receipt_section = render_receipt_section(settlement_receipt, ws, is_en=self._language == "en")
        if receipt_section:
            yield receipt_section + "\n\n"
        if not self.llm_available or not self.llm:
            yield self._offline_global_narrative(ws, faction_decisions, year=year, season=season, receipt=settlement_receipt)
            return

        is_en = self._language == "en"
        system_prompt = self._get_global_narrative_system_prompt(is_en)

        user_prompt = build_global_narrative_prompt(
            ws, faction_decisions, baseline, settlement_receipt,
            scenario=scenario, year=year, season=season, history_events=history_events,
            is_en=is_en,
        )

        import logging

        _logger = logging.getLogger("histrategy.narrative_stream")

        try:
            chunk_count = 0
            for chunk in self.llm.chat_stream(
                [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
                temperature=0.7,
                max_tokens=3072,
                stream_timeout=45.0,  # Fall back to offline after 45s instead of hanging
                metadata={
                    "category": "global_narrative",
                    "room_id": room_id,
                    "scenario": scenario,
                },
            ):
                chunk_count += 1
                yield chunk
            _logger.info(
                "[room=%s] Global narrative stream: %d chunks from LLM",
                room_id,
                chunk_count,
            )
        except Exception as e:
            _logger.error(
                "[room=%s] Global narrative LLM stream FAILED, falling back to offline: %s",
                room_id,
                str(e)[:200],
            )
            yield self._offline_global_narrative(ws, faction_decisions, year=year, season=season, receipt=settlement_receipt)

    def _offline_global_narrative(
        self, ws, faction_decisions: dict[str, str], year: int | None = None, season=None, receipt=None
    ) -> str:
        """Deterministic fallback when LLM is unavailable.

        Produces a readable chronicle summary instead of dumping raw decision text.
        Raw player commands are never suitable as public-facing narrative —
        they contain typos, informal language, and private tactical intent.

        year/season: optional PROCESSED-quarter overrides (H39c).
        """
        is_en = self._language == "en"
        year = year if year is not None else ws.year
        season = (
            season
            if season is not None
            else (getattr(ws.season, "cn", str(ws.season)) if hasattr(ws, "season") else "?")
        )
        season = narrative_season_label(season, is_en)
        season_label = f"{season} {year}" if is_en else f"{year}年{season}"

        # Era line for immersion
        era_info = self._ERA_MAP.get(self._scenario)
        if era_info and not is_en:
            reign_name, base_year = era_info
            era_year = year - base_year + 1
            if era_year < 1:
                era_str = f"{reign_name}前{abs(era_year - 1)}年"
            elif era_year == 1:
                era_str = f"{reign_name}元年"
            else:
                era_str = f"{reign_name}{self._number_to_chinese(era_year)}年"
            era_line = f"{era_str}{season}，天下纷争未休。"
        else:
            era_line = (
                f"Year {year}, {season} — the realm remains in turmoil."
                if is_en
                else f"{year}年{season}，天下纷争未休。"
            )

        lines = []
        header = f"### {season_label} · {'Annals' if is_en else '大事纪'}"
        lines.append(header)
        lines.append("")
        lines.append(era_line)
        lines.append("")

        # Per-faction status summaries (decision content replaced with intent summary)
        for fid in (receipt.get("faction_states", {}) if receipt else faction_decisions):
            faction = ws.factions.get(fid)
            if not faction:
                continue
            fname = getattr(faction, "name_en", "") if (is_en and getattr(faction, "name_en", "")) else faction.name
            troops = getattr(faction, "strength_actual", 0)
            treasury = int(getattr(faction, "treasury", 0) or 0)
            food = int(getattr(faction, "food", 0) or 0)
            morale = getattr(faction, "morale_actual", 50)
            territories = list(getattr(faction, "territories", []) or [])
            terr_count = len(territories)
            if receipt:
                state = receipt["faction_states"][fid]
                troops = state["strength"]
                treasury = state["treasury"]
                food = state["food"]
                morale = state["morale"]
                terr_count = len(receipt.get("faction_owners", {}).get(fid, []))

            # Summarize faction status without exposing raw decision text
            if is_en:
                lines.append(
                    f"**{fname}**: {troops:,} troops, {treasury:,} gold, "
                    f"{food:,} grain, morale {morale}, {terr_count} cities."
                )
            else:
                lines.append(
                    f"**{fname}**：兵力{troops:,}，府库{treasury:,}，存粮{food:,}，民心{morale}，城池{terr_count}座。"
                )

        lines.append("")
        if is_en:
            lines.append(
                "_The court chronicler records this quarter's events. "
                "Detailed narratives will be generated in the next turn._"
            )
        else:
            lines.append("_史官如实记录本季度各势力概况。详细的战报叙事将在下一回合中生成。_")

        return "\n".join(lines)

    def _build_narrative_context(
        self,
        tr: TurnResult,
        deviation: float = 0.0,
        averted_events: list[str] | None = None,
        world_state: WorldState | None = None,
    ) -> str:
        """Build a structured text context from a TurnResult for LLM input."""
        lines: list[str] = []

        # ── Time context with scenario/era awareness ──
        time_line = f"## 当前时间\n{tr.year}年{tr.season.cn} | 第{tr.turn_number}回合"
        if self._scenario:
            scenario_names = {
                "three-kingdoms": "三國志略（三国时期）",
                "nanming": "山河鼎革（南明弘光时期）",
                "rome-triumvirate": "Rome Triumvirate",
            }
            sn = scenario_names.get(self._scenario, self._scenario)
            time_line += f"\n时代背景: {sn}（{tr.year}年）"
        time_line += "\n"
        lines.append(time_line)

        # Player's original decision — critical for narrative accuracy
        if getattr(tr, "player_decision", ""):
            lines.append("## 君主决策（原文）")
            lines.append(tr.player_decision)
            lines.append("")

        # Parsed commands with notes
        if getattr(tr, "parsed_commands", None) or getattr(tr, "player_commands", []):
            lines.append("## 解析后的军令")
            for cmd in getattr(tr, "parsed_commands", None) or tr.player_commands:
                cmd_type = getattr(cmd, "type", "?")
                cmd_params = getattr(cmd, "params", {})
                cmd_notes = getattr(cmd, "notes", "")
                params_str = ", ".join(f"{k}={v}" for k, v in cmd_params.items())
                line = f"- {cmd_type}: {params_str}"
                if cmd_notes:
                    line += f"  [{cmd_notes}]"
                lines.append(line)
            lines.append("")

        # Climate events
        if tr.climate_events:
            lines.append("## 天时气候")
            for tid, event in tr.climate_events.items():
                if event.value != "normal":
                    lines.append(f"- {tid}: {event.value}")
            if all(e.value == "normal" for e in tr.climate_events.values()):
                lines.append("全境风调雨顺")
            lines.append("")

        # Resource changes
        if tr.resource_changes:
            lines.append("## 资源变化")
            for fid, changes in tr.resource_changes.items():
                parts = []
                if changes.get("food_delta", 0):
                    parts.append(f"粮草{changes['food_delta']:+d}")
                if changes.get("tax_revenue", 0):
                    parts.append(f"税收+{changes['tax_revenue']}")
                if changes.get("treasury_spent", 0):
                    parts.append(f"支出-{changes['treasury_spent']}")
                if parts:
                    lines.append(f"- {fid}: {', '.join(parts)}")
            lines.append("")

        # Battles
        if tr.battles:
            lines.append("## 兵争武事")
            for b in tr.battles:
                lines.append(f"- {b.location}: {b.attacker_id} vs {b.defender_id} → {b.result.value}")
                if b.territory_captured:
                    lines.append(f"  → 领地易手: {b.location} 归 {b.attacker_id}")
                atk_loss = sum(b.attacker_casualties.values())
                def_loss = sum(b.defender_casualties.values())
                lines.append(f"  伤亡: 攻方{atk_loss} 守方{def_loss}")
            lines.append("")

        # Character events — **只报叛逃/忠诚变化，绝不报人物亡故**
        # 2026-10-12 用户裁定：孙坚/董卓/吕布/袁绍… 这类人物的生死不是玩家
        # 需要关心的事，叙事层不得再出现死讯。引擎内部照旧维护存活状态。
        living_events = [evt for evt in tr.character_events if "death" not in str(evt.get("type", "")).lower()]
        if living_events:
            lines.append("## 人物变易")
            for evt in living_events:
                t = evt.get("type", "?")
                name = evt.get("character_name", "?")
                if t == "defection":
                    lines.append(f"- {name} 叛逃")
                elif t in ("loyalty_impact", "loyalty_change"):
                    lines.append(f"- {name} 忠诚度变化 {evt.get('delta', 0):+d}")
                else:
                    lines.append(f"- {name}: {t}")
            lines.append("")

        # Faction snapshots & territories grounding
        if world_state:
            lines.append("## 天下势力及控制城池")
            for _, fs in world_state.factions.items():
                if not fs.is_active:
                    continue
                ruler_name = "未知"
                if fs.ruler_id in world_state.characters:
                    ruler_name = world_state.characters[fs.ruler_id].name
                else:
                    ruler_name = fs.ruler_id

                t_names = []
                for tid in fs.territories:
                    t = world_state.territories.get(tid)
                    if t:
                        t_names.append(t.name)

                tech_strs = []
                if hasattr(fs, "tech_levels") and fs.tech_levels:
                    for tech_name, val in fs.tech_levels.items():
                        tech_strs.append(f"{tech_name}Lvl.{val}")
                tech_info = f"，科技: {', '.join(tech_strs)}" if tech_strs else ""

                t_str = ", ".join(t_names) if t_names else "无"
                lines.append(
                    f"- {fs.name}（君主: {ruler_name}）: 兵力{fs.strength_actual:,}，"
                    f"资金{fs.treasury:,}，粮草{fs.food:,}。控制城池: {t_str}{tech_info}"
                )
            lines.append("")

            # 已亡故人物清单不再注入叙事提示词（2026-10-12 用户裁定）。
            # 过去这里注入「已亡故/不活跃人物」，LLM 便每季复述「此前 X、Y 亦已物故」，
            # 而引擎的死亡状态本就每季重算（见 narrative_names 模块注释）——读者看到的
            # 只是一串毫不相关的死讯。人物生死不入叙事，故无需此清单。
        elif tr.faction_snapshots:
            lines.append("## 天下态势")
            for _, fs in tr.faction_snapshots.items():
                if not fs.is_active:
                    continue
                lines.append(
                    f"- {fs.name}: 兵力{fs.strength_actual:,} 领地{len(fs.territories)} "
                    f"资金{fs.treasury:,} 粮草{fs.food:,}"
                )
            lines.append("")

        lines.append("请将以上数据撰写为史书纪事。")


        return "\n".join(lines)

    # Era definitions for known scenarios: (reign_name, base_year)
    _ERA_MAP: dict[str, tuple[str, int]] = {
        "three-kingdoms": ("建安", 196),
        "nanming": ("弘光", 1645),
    }

    @staticmethod
    def _number_to_chinese(n: int) -> str:
        """Convert a number below 100 to Chinese numerals."""
        if n < 1 or n >= 100:
            return str(n)
        digits = ["", "一", "二", "三", "四", "五", "六", "七", "八", "九"]
        tens_digit = ["", "十", "二十", "三十", "四十", "五十", "六十", "七十", "八十", "九十"]
        if n < 10:
            return digits[n]
        t = n // 10
        u = n % 10
        return tens_digit[t] + digits[u]

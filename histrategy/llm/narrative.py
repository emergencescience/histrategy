"""
Narrative Engine — read-only LLM narrative generation for 三國志略 v2.

Consumes physics engine output (TurnResult) and produces 文白相间
(classical/vernacular hybrid) historical chronicle text. Never modifies game state.

Global chronicles are deterministic settlement reports.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from histrategy_engine.world import TurnResult, WorldState

    from .adapter import LLMAdapter

from .narrative_context import build_global_narrative_prompt

# ─── Narrative generation prompt (read-only, no state mutation) ──

# Prompts are now loaded from external files via .prompt_loader



class NarrativeEngine:
    """Read-only narrative generator for the histrategy v2 physics engine.

    Produces historical chronicle text from engine output
    without modifying game state.

    Global chronicles do not require an LLM.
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
        """Yield the same report as the synchronous API."""
        yield self.generate_global_narrative(
            ws, faction_decisions, baseline, macro_delta=macro_delta,
            history_events=history_events, room_id=room_id, scenario=scenario,
            year=year, season=season, settlement_receipt=settlement_receipt,
        )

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

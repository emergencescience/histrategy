"""
State Applier + Turn Memory — safely applies validated LLM deltas to WorldState.

StateApplier: Mutates WorldState based on validated delta, with all
hard constraints already checked by GuardrailValidator.

TurnMemory: Append-only JSONL log of turn summaries + persistent effects.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from histrategy_engine.world import WorldState

logger = logging.getLogger(__name__)


# ═══════════════════════════════════════════════════════════════
# Deterministic combat grounding constants (P4 — fairness).
# The physics engine does not know who is human: territory and troop
# outcomes flow from FORCE RATIOS + morale, not from LLM narrative alone.
# ═══════════════════════════════════════════════════════════════
_DEFENDER_TERRAIN_BONUS = 1.15  # defending your own city is easier
_MIN_ACTIVE_TROOPS = 500  # an active faction never drops below this from one battle
_MAX_BATTLE_LOSS_FRAC = 0.40  # a single battle can cost at most 40% of an army
_MIN_BATTLE_LOSS_FRAC = 0.02  # even a rout costs the winner something
_BASE_ATTRITION = 0.10  # baseline per-battle attrition scalar
_TERRITORY_CAPTURE_POWER_RATIO = (
    1.0  # attacker effective power must exceed this × defender's (local superiority, after terrain bonus)
)
_MORALE_COLLAPSE_THRESHOLD = 20  # defender morale below this → city may fall regardless of force
_MORALE_EVENT_CAP = 15  # single-turn morale change hard cap
_TROOP_ABSORB_FRAC = 0.15  # captured city → victor absorbs this fraction of loser's troops
_MORALE_EQUILIBRIUM = 55  # wartime morale mean-reversion target
_MORALE_REVERT_MAX = 3  # max mean-reversion step per quarter


def _local_faction_id_map(ws) -> dict:
    """name/id → faction pinyin id (inlined to avoid circular import)."""
    m: dict = {}
    for fid, f in ws.factions.items():
        m[fid] = fid
        name = getattr(f, "name", "")
        if name:
            m[name] = fid
    return m


def _local_territory_id_map(ws) -> dict:
    m: dict = {}
    for tid, t in ws.territories.items():
        m[tid] = tid
        name = getattr(t, "name", "")
        if name:
            m[name] = tid
    return m


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


class StateApplier:
    """Safely applies validated LLM delta to WorldState."""

    # ── Symmetric multi-faction settlement (QuarterlyResolver path) ──
    @staticmethod
    def apply_macro_delta(
        delta: dict,
        world_state: WorldState,
        baseline: object = None,
        *,
        battle_orders=None,
    ) -> dict:
        """Apply a MacroPolicyEngine delta to a symmetric-mode WorldState.

        Unlike ``apply()`` (which reads ``battle_overrides`` and mutates
        ``ws.armies``), this reads the ACTUAL MacroPolicyEngine schema
        (``battle_results``, ``morale_events``, ``npc_faction_actions``) and
        mutates scalar ``strength_actual`` / ``faction.territories`` — the
        representation the symmetric engine actually uses.

        Combat is GROUNDED deterministically: casualties and territory
        capture are decided by force-ratio + morale, with the LLM's numbers
        only used as a clamped hint. This prevents "conquest by prose" (P4)
        and guarantees troops/territory change incrementally (P1/P2).
        """
        summary = {
            "battles_settled": 0,
            "territories_captured": 0,
            "troops_lost": 0,
            "morale_changes": 0,
            "npc_actions": 0,
            "factions_defeated": 0,
        }
        ws = world_state
        fmap = _local_faction_id_map(ws)
        tmap = _local_territory_id_map(ws)

        # 1) Morale events (LLM) — hard-capped to ±15 per quarter.
        for me in delta.get("morale_events", []):
            fid = fmap.get(me.get("faction", ""), me.get("faction", ""))
            f = ws.factions.get(fid)
            if not f:
                continue
            # 布景势力不参与结算 → morale 事件同样跳过（见 _apply_morale_event）
            if not _is_settled_faction(ws, fid):
                continue
            ch = _clamp(int(me.get("change", 0) or 0), -_MORALE_EVENT_CAP, _MORALE_EVENT_CAP)
            if ch:
                f.morale_actual = _clamp(getattr(f, "morale_actual", 50) + ch, 0, 100)
                summary["morale_changes"] += 1

        # 2) Battle results → deterministic casualty + territory settlement.
        used_orders = set()
        for battle in getattr(baseline, "battles", None) or []:
            actor = getattr(battle, "attacker_id", "")
            if actor in ws.armies:
                actor = ws.armies[actor].faction_id
            used_orders.add((actor, getattr(battle, "location", "")))
        # A structured order is permission to attempt a march. When the
        # deterministic march fails, a macro proposal cannot revive the attack.
        attempted_attacks = set()
        arrived_attacks = set()
        for outcome in getattr(baseline, "command_outcomes", ()) or ():
            if outcome.get("command_type") != "attack":
                continue
            params = outcome.get("params", {})
            target = params.get("destination") or params.get("target_territory") or params.get("territory")
            if not target:
                continue
            key = (outcome.get("faction_id"), target)
            attempted_attacks.add(key)
            if outcome.get("success") and outcome.get("to") == target:
                arrived_attacks.add(key)
        blocked_attacks = attempted_attacks - arrived_attacks
        for br in delta.get("battle_results", []):
            _settle_battle(
                br, ws, fmap, tmap, summary, battle_orders=battle_orders,
                used_orders=used_orders, blocked_attacks=blocked_attacks,
            )
        # 3) NPC autonomous economic/military actions.
        for nfa in delta.get("npc_faction_actions", []):
            _apply_npc_faction_action(nfa, ws, fmap, summary)

        # 4) Morale mean-reversion — de-pin extremes from 0/100 (P3).
        for f in ws.factions.values():
            m = getattr(f, "morale_actual", 50)
            if abs(m - _MORALE_EQUILIBRIUM) > 25:
                step = _clamp(round((_MORALE_EQUILIBRIUM - m) * 0.12), -_MORALE_REVERT_MAX, _MORALE_REVERT_MAX)
                f.morale_actual = _clamp(m + step, 0, 100)

        # 5) 势力永生：无灭亡判定（移除 auto-surrender）。
        #    失去城池的势力仍作为流亡军/流亡朝廷继续存在。

        return summary

    @staticmethod
    def apply(
        delta: dict,
        world_state: WorldState,
    ) -> dict:
        """Apply a validated delta to the world state.

        Args:
            delta: Sanitized delta from GuardrailValidator
            world_state: Mutable WorldState (modified in place)

        Returns:
            Summary dict of applied changes for logging
        """
        summary = {
            "battles_modified": 0,
            "morale_changes": 0,
            "political_events": 0,
            "npc_actions": 0,
            "butterfly_effects": 0,
            "troops_lost": 0,
        }

        # ── Apply battle overrides ──
        for bo in delta.get("battle_overrides", []):
            losses = _apply_battle_override(bo, world_state)
            summary["battles_modified"] += 1
            summary["troops_lost"] += losses["attacker"] + losses["defender"]

        # ── Apply morale events ──
        for me in delta.get("morale_events", []):
            _apply_morale_event(me, world_state)
            summary["morale_changes"] += 1

        # ── Political events (log only, no state mutation unless specified) ──
        for pe in delta.get("political_events", []):
            logger.info(
                "Political event: %s — %s",
                pe.get("faction", "?"),
                pe.get("description", ""),
            )
            summary["political_events"] += 1

        # ── NPC actions (delegated to TurnController, not applied here) ──
        summary["npc_actions"] = len(delta.get("npc_faction_actions", []))
        summary["butterfly_effects"] = 0  # butterfly_effects removed from schema

        return summary


def _apply_battle_override(bo: dict, ws) -> dict[str, int]:
    """Apply a single battle override and return actual army losses."""
    location = bo.get("location", "")
    casualties = bo.get("casualties", {})
    losses = {"attacker": 0, "defender": 0}

    # Apply casualties to armies at this location
    # Auto-detect attacker/defender: attacker is the faction NOT owning the territory
    territory = ws.territories.get(location)
    defender_id = bo.get("defender_id", territory.owner_id if territory else "")
    attacker_id = bo.get("attacker_id", "")

    for army in ws.armies.values():
        if army.location != location:
            continue
        if army.total_troops <= 0:
            continue

        # Determine if this army is attacker or defender
        is_defender = army.faction_id == defender_id
        is_attacker = army.faction_id != defender_id

        if is_attacker and (not attacker_id or army.faction_id == attacker_id):
            loss = casualties.get("attacker", 0)
            before = army.total_troops
            _reduce_army(army, loss)
            losses["attacker"] += before - army.total_troops
        elif is_defender:
            loss = casualties.get("defender", 0)
            before = army.total_troops
            _reduce_army(army, loss)
            losses["defender"] += before - army.total_troops

    # Handle territory capture
    before_owner = territory.owner_id if territory else ""
    if bo.get("territory_captured") and territory:
        # Find attacker ID from context
        for army in ws.armies.values():
            if army.location == location and army.total_troops > 0:
                territory.owner_id = army.faction_id
                from histrategy_engine.world import sync_faction_territories

                sync_faction_territories(ws)
                break

    # Handle captured characters
    for char_id in bo.get("captured_characters", []):
        char = ws.characters.get(char_id)
        if char and char.alive:
            char.faction_id = ""  # Captured — removed from faction
            char.is_commanding = False
            char.is_governor = False

    captured = bool(territory and before_owner and territory.owner_id != before_owner)
    bo["settled"] = {
        "captured": captured,
        "reason": "ownership_changed" if captured else "defense_held",
        "attacker_losses": losses["attacker"],
        "defender_losses": losses["defender"],
    }
    return losses


def _is_settled_faction(ws, faction_id: str) -> bool:
    """是否对该势力做每回合结算（见 WorldState.settled_faction_ids）。

    空列表 = 全部结算（向后兼容）。
    """
    try:
        from histrategy_engine.world import is_settled

        return is_settled(ws, faction_id)
    except ImportError:  # pragma: no cover
        return True


def _apply_morale_event(me: dict, ws) -> None:
    """Apply a single morale event."""
    faction_id = me.get("faction", "")
    faction = ws.factions.get(faction_id)
    if not faction:
        return
    # 2026-10-04: 布景势力（minor_npc / npc_only）不参与结算 → 宏观层的 morale
    # 事件也跳过。**只跳过 morale**，绝不能在这里跳过 strength/领土：布景势力
    # 必须仍然能被攻灭、能被夺城（那是战斗的正当结果）。
    if not _is_settled_faction(ws, faction_id):
        return
    change = me.get("change", 0)
    current = getattr(faction, "morale_actual", 50)
    faction.morale_actual = max(0, min(100, current + change))


# ═══════════════════════════════════════════════════════════════
# Deterministic combat settlement (symmetric multi-faction engine)
# ═══════════════════════════════════════════════════════════════


def _settle_battle(
    br: dict, ws, fmap: dict, tmap: dict, summary: dict, *,
    battle_orders=None, used_orders=None, blocked_attacks=(),
) -> None:
    """Settle one battle_results entry against scalar faction strength.

    Force-ratio grounded: the LLM narrates, but Python decides how many
    troops die and whether a city actually changes hands.
    """
    br.pop("graph_check", None)
    br.pop("order_check", None)
    loc = tmap.get(br.get("location", ""), br.get("location", ""))
    territory = ws.territories.get(loc)
    # Persist canonical identifiers so receipts never depend on model aliases.
    br["location"] = loc

    atk = fmap.get(br.get("attacker", ""), br.get("attacker", ""))
    dfd_raw = br.get("defender", "") or br.get("defender_faction", "")
    dfd = fmap.get(dfd_raw, dfd_raw)
    if not dfd and territory:
        dfd = territory.owner_id

    af = ws.factions.get(atk)
    df = ws.factions.get(dfd)
    br["attacker"] = atk
    br["defender"] = dfd
    if not af or not df or atk == dfd:
        br["settled"] = {
            "captured": False,
            "reason": "invalid_faction",
            "attacker_losses": 0,
            "defender_losses": 0,
        }
        return
    if not getattr(af, "is_active", True) or not getattr(df, "is_active", True):
        br["settled"] = {
            "captured": False,
            "reason": "inactive_faction",
            "attacker_losses": 0,
            "defender_losses": 0,
        }
        return
    if not territory:
        br["settled"] = {
            "captured": False,
            "reason": "invalid_location",
            "attacker_losses": 0,
            "defender_losses": 0,
        }
        return

    from histrategy_engine.military.attack_access import check_attack_access

    source = None
    if battle_orders is not None:
        order = next((item for item in battle_orders if item.attacker == atk and item.target == loc), None)
        reason = None
        if order is None:
            reason = "no_confirmed_attack"
        elif (atk, loc) in used_orders:
            reason = "attack_already_settled"
        elif (atk, loc) in blocked_attacks:
            reason = "attack_did_not_arrive"
        elif order.defender != dfd:
            reason = "stale_attack_order"
        if reason:
            br["order_check"] = {"allowed": False, "reason": reason}
            br["territory_captured"] = False
            br["result"] = "blocked"
            br["settled"] = {"captured": False, "reason": reason, "attacker_losses": 0, "defender_losses": 0}
            return
        br["order_check"] = {"allowed": True, **order.to_dict()}
        used_orders.add((atk, loc))
        source = order.source or None

    access = check_attack_access(ws, atk, loc, source_id=source)
    br["graph_check"] = access.to_dict()
    if not access.allowed or territory.owner_id != dfd:
        # Impossible or stale battles must not consume troops before rejection.
        br["territory_captured"] = False
        br["result"] = "blocked"
        br["settled"] = {
            "captured": False,
            "reason": access.reason if not access.allowed else "defender_not_owner",
            "attacker_losses": 0,
            "defender_losses": 0,
        }
        return

    a_tr = max(0, int(getattr(af, "strength_actual", 0)))
    d_tr = max(0, int(getattr(df, "strength_actual", 0)))
    if a_tr <= 0 or d_tr <= 0:
        br["settled"] = {
            "captured": False,
            "reason": "no_active_forces",
            "attacker_losses": 0,
            "defender_losses": 0,
        }
        return

    a_mor = getattr(af, "morale_actual", 50)
    d_mor = getattr(df, "morale_actual", 50)

    # ── Effective combat power (troops weighted by morale + terrain) ──
    # H36c: Morale → Lanchester α coefficient (steeper mapping).
    # α = 0.5 + morale / 170
    #   morale 0   → α = 0.50 (broken — 50% combat effectiveness)
    #   morale 50  → α = 0.79 (shaken)
    #   morale 85  → α = 1.00 (elite baseline)
    #   morale 100 → α = 1.09 (zealous — 109% effectiveness)
    a_morale_mult = 0.5 + a_mor / 170.0
    d_morale_mult = 0.5 + d_mor / 170.0
    a_pow = a_tr * a_morale_mult
    terrain = _DEFENDER_TERRAIN_BONUS if (territory and territory.owner_id == dfd) else 1.0
    d_pow = d_tr * d_morale_mult * terrain
    ratio = a_pow / max(d_pow, 1.0)

    # ── Deterministic casualties: morale directly modifies loss fraction ──
    # High morale → fewer losses (troops fight harder, retreat in order)
    # Low morale → more losses (routes, desertion during battle)
    # Baseline: 10% attrition, scaled by force ratio
    atk_morale_loss_mod = 2.0 - a_morale_mult  # 1.0 at 100 mor, 1.4 at 0 mor (40% more losses)
    def_morale_loss_mod = 2.0 - d_morale_mult
    atk_loss_frac = _clamp(
        _BASE_ATTRITION * atk_morale_loss_mod / max(ratio, 0.25), _MIN_BATTLE_LOSS_FRAC, _MAX_BATTLE_LOSS_FRAC
    )
    def_loss_frac = _clamp(
        _BASE_ATTRITION * def_morale_loss_mod * max(ratio, 0.25), _MIN_BATTLE_LOSS_FRAC, _MAX_BATTLE_LOSS_FRAC
    )
    det_atk_loss = int(a_tr * atk_loss_frac)
    det_def_loss = int(d_tr * def_loss_frac)

    # ── Blend with LLM hint, clamped to [0.5×, 1.5×] of deterministic ──
    cas = br.get("casualties", {}) or {}
    llm_atk = _sum_casualties(cas.get("attacker"))
    llm_def = _sum_casualties(cas.get("defender"))
    atk_loss = _blend_casualty(det_atk_loss, llm_atk)
    def_loss = _blend_casualty(det_def_loss, llm_def)

    # ── Apply casualties (floor active factions at _MIN_ACTIVE_TROOPS) ──
    af.strength_actual = max(_MIN_ACTIVE_TROOPS, a_tr - atk_loss)
    df.strength_actual = max(_MIN_ACTIVE_TROOPS, d_tr - def_loss)
    actual_atk_loss = max(0, a_tr - af.strength_actual)
    actual_def_loss = max(0, d_tr - df.strength_actual)
    summary["troops_lost"] += actual_atk_loss + actual_def_loss
    summary["battles_settled"] += 1

    # ── Territory capture: decided by DETERMINISTIC force ratio + morale ──
    # The physics engine is the authority (P4 — fairness): territory changes
    # hands when the attacker has local superiority OR the defender's morale
    # collapses. The LLM's narrative "result" string is NOT a gate — it uses a
    # different vocabulary (decisive_victory/crushing_defeat/...) that never
    # matched the old hardcoded ("attack_win", "rout") check, which silently
    # vetoed every capture and froze the map into a permanent stalemate.
    force_permits = a_pow > d_pow * _TERRITORY_CAPTURE_POWER_RATIO
    morale_collapse = d_mor < _MORALE_COLLAPSE_THRESHOLD
    capture_authorized = force_permits or morale_collapse

    captured = False
    reason = None
    if territory.owner_id == atk:
        reason = "already_owned"
    elif not capture_authorized:
        reason = "insufficient_power"
    else:
        _transfer_territory(loc, atk, dfd, ws, summary)
        # capture morale swing
        af.morale_actual = _clamp(getattr(af, "morale_actual", 50) + 5, 0, 100)
        df.morale_actual = _clamp(getattr(df, "morale_actual", 50) - 8, 0, 100)
        # 势力永生：失去最后一座城池不再判灭亡，作为流亡军继续存在。
        captured = True
        reason = "morale_collapse" if morale_collapse and not force_permits else "force_superiority"

    # Persist the settled outcome so battle records and narratives agree with world state.
    br["territory_captured"] = captured
    br["settled"] = {
        "captured": captured,
        "reason": reason,
        "attacker_losses": max(actual_atk_loss, a_tr - af.strength_actual),
        "defender_losses": max(actual_def_loss, d_tr - df.strength_actual),
        "power_ratio": round(ratio, 3),
    }
    if captured:
        br["result"] = "capture"
    elif not br.get("result") or br.get("result") in ("capture", "attack_win", "rout"):
        br["result"] = "defense_held"


def _sum_casualties(v) -> int:
    """battle_results casualties may be a scalar or {unit_type: n} dict."""
    if isinstance(v, dict):
        return int(sum(x for x in v.values() if isinstance(x, (int, float))))
    if isinstance(v, (int, float)):
        return int(v)
    return 0


def _blend_casualty(deterministic: int, llm_hint: int) -> int:
    """Average deterministic + LLM hint, clamped to [0.5×, 1.5×] deterministic."""
    if llm_hint <= 0:
        return deterministic
    lo = int(deterministic * 0.5)
    hi = int(deterministic * 1.5)
    blended = (deterministic + _clamp(llm_hint, lo, hi)) // 2
    return max(0, blended)


def _attacker_borders_territory(attacker_id: str, target_id: str, ws) -> bool:
    """Compatibility query; geographic rules live in the domain package."""
    from histrategy_engine.military.attack_access import check_attack_access

    access = check_attack_access(ws, attacker_id, target_id)
    return access.allowed or access.reason == "already_owned"


def _transfer_territory(loc: str, new_owner: str, old_owner: str, ws, summary: dict) -> None:
    """Move a territory + absorb a slice of the loser's troops."""
    territory = ws.territories.get(loc)
    if not territory or new_owner not in ws.factions:
        return
    # 单一权威源：以 territory.owner_id 为准（不信任 LLM 声称的 old_owner）。
    # 仅当 owner_id 缺失/无效时，才退回调用方传入的 old_owner 作兜底。
    old = getattr(territory, "owner_id", "") or ""
    if old not in ws.factions:
        if old:
            logger.warning(
                "[owner_id-invalid] territory %s owner_id=%r not a faction, falling back to old_owner=%r",
                loc,
                old,
                old_owner,
            )
        else:
            logger.warning(
                "[owner_id-empty] territory %s has empty owner_id "
                "(deserialization loss?), falling back to old_owner=%r",
                loc,
                old_owner,
            )
        old = old_owner if old_owner in ws.factions else ""
    territory.owner_id = new_owner
    from histrategy_engine.world import sync_faction_territories

    sync_faction_territories(ws)
    summary["territories_captured"] += 1

    # Absorb a fraction of the loser's per-city troops into the victor.
    if old and old in ws.factions:
        old_faction = ws.factions[old]
        per_city = old_faction.strength_actual / max(len(old_faction.territories) + 1, 1)
        absorbed = int(per_city * _TROOP_ABSORB_FRAC)
        if absorbed > 0:
            old_faction.strength_actual = max(_MIN_ACTIVE_TROOPS, old_faction.strength_actual - absorbed)
            ws.factions[new_owner].strength_actual = getattr(ws.factions[new_owner], "strength_actual", 0) + absorbed

    # ── P0-3: 攻城掠夺 (conquest loot) ──
    # 90a7cac: conquering cities NEVER enriched the attacker (treasury pinned
    # <10k for 18 consecutive quarters) → expansion deepened the death spiral
    # instead of relieving it. Loot scales with the city's population so
    # conquest is a real recovery lever: gold ≈ 6% of pop, food ≈ 25%.
    # (襄阳 ~100k pop → ~6,000 gold + ~25,000 food ≈ a full quarter of income.)
    victor = ws.factions[new_owner]
    pop = int(getattr(territory, "population", 0) or 0)
    if pop > 0:
        loot_gold = max(1500, int(pop * 0.06))
        loot_food = max(3000, int(pop * 0.25))
        victor.treasury = getattr(victor, "treasury", 0) + loot_gold
        victor.food = getattr(victor, "food", 0) + loot_food
        summary.setdefault("loot_gold", 0)
        summary["loot_gold"] += loot_gold
        logger.info(
            "Conquest loot: %s took %s → +%d gold, +%d food",
            new_owner,
            loc,
            loot_gold,
            loot_food,
        )


def _apply_npc_faction_action(nfa: dict, ws, fmap: dict, summary: dict) -> None:
    """Apply an NPC faction's autonomous economic/military action."""
    fid = fmap.get(nfa.get("faction", ""), nfa.get("faction", ""))
    faction = ws.factions.get(fid)
    if not faction or fid == getattr(ws, "player_faction_id", None):
        return
    if not getattr(faction, "is_active", True):
        return
    action_type = nfa.get("action_type", "none")
    params = nfa.get("params", {}) or {}
    summary["npc_actions"] += 1

    if action_type == "conscript":
        # The quarterly engine settles recruitment. Ignore LLM conscription to prevent double counting.
        logger.info(
            "NPC %s conscript action IGNORED — now auto-calculated by quarterly_engine",
            fid,
        )
        return
    elif action_type == "develop":
        cost = int(params.get("cost", 300) or 300)
        if faction.treasury >= cost:
            faction.treasury -= cost
            faction.economy_actual = min(100, getattr(faction, "economy_actual", 50) + 5)
    elif action_type == "diplomacy":
        target = fmap.get(nfa.get("target", ""), nfa.get("target", ""))
        if target in ws.factions and hasattr(faction, "relations"):
            rel_delta = int(params.get("relation_delta", 10) or 10)
            cur = faction.relations.get(target, 0)
            faction.relations[target] = _clamp(cur + rel_delta, -100, 100)
    elif action_type == "tax":
        if hasattr(faction, "tax_rate"):
            # H38d: 统一键名 (rate | tax_rate | new_rate) — macro-sim 输出 new_rate
            _rate = params.get("rate") or params.get("tax_rate") or params.get("new_rate") or 0.3
            faction.tax_rate = _clamp(float(_rate), 0.05, 0.6)
    # declare_war / naval_blockade resolve via battle_results next quarter.


def _reduce_army(army, loss: int) -> None:
    """Reduce army troop count proportionally across unit types."""
    if loss <= 0 or army.total_troops <= 0:
        return
    ratio = min(1.0, loss / army.total_troops)
    for unit_type in list(army.units.keys()):
        army.units[unit_type] = max(0, int(army.units[unit_type] * (1 - ratio)))


# ═══════════════════════════════════════════════════════════════
# Turn Memory
# ═══════════════════════════════════════════════════════════════


class TurnMemory:
    """Append-only turn history and persistent effects tracker."""

    def __init__(self, data_dir: str | Path = ""):
        self.data_dir = Path(data_dir) if data_dir else Path.home() / ".histrategy"
        self.memory_dir = self.data_dir / "memory"
        self.memory_dir.mkdir(parents=True, exist_ok=True)

    def record_turn(
        self,
        room_id: str,
        turn_number: int,
        year: int,
        season: str,
        player_decision: str,
        outcome_summary: str,
        key_events: list[str],
        state_snapshot: dict,
        persistent_effects: list[dict],
    ) -> dict:
        """Record a turn to the append-only memory log.

        Returns the recorded entry.
        """
        entry = {
            "turn": turn_number,
            "year": year,
            "season": season,
            "player_decision": player_decision,
            "outcome_summary": outcome_summary,
            "key_events": key_events,
            "state_snapshot": state_snapshot,
            "persistent_effects": persistent_effects,
        }

        # Append to turn log
        log_path = self.memory_dir / room_id / "turn_memory.jsonl"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

        # Update persistent effects
        if persistent_effects:
            self._update_persistent_effects(room_id, persistent_effects)

        return entry

    def clean_future_turns(self, room_id: str, current_turn: int) -> None:
        """Truncate/remove any memory entries from turn >= current_turn."""
        log_path = self.memory_dir / room_id / "turn_memory.jsonl"
        if not log_path.exists():
            return

        valid_entries = []
        with open(log_path, encoding="utf-8") as f:
            for line in f:
                try:
                    entry = json.loads(line)
                    if entry.get("turn", 0) < current_turn:
                        valid_entries.append(line)
                except json.JSONDecodeError:
                    continue

        # Overwrite file with only valid entries
        with open(log_path, "w", encoding="utf-8") as f:
            f.writelines(valid_entries)

        # Also update persistent effects
        effects_path = self.memory_dir / room_id / "persistent_effects.json"
        if effects_path.exists():
            try:
                with open(effects_path, encoding="utf-8") as f:
                    effects = json.load(f)
                valid_effects = [e for e in effects if e.get("turn", 0) < current_turn]
                with open(effects_path, "w", encoding="utf-8") as f:
                    json.dump(valid_effects, f, ensure_ascii=False, indent=2)
            except Exception:
                pass

    def get_recent_turns(self, room_id: str, n: int = 5) -> list[dict]:
        """Get the most recent N turns from memory."""
        log_path = self.memory_dir / room_id / "turn_memory.jsonl"
        if not log_path.exists():
            return []

        turns: list[dict] = []
        with open(log_path, encoding="utf-8") as f:
            for line in f:
                try:
                    turns.append(json.loads(line))
                except json.JSONDecodeError:
                    continue

        return turns[-n:]

    def get_persistent_effects(self, room_id: str) -> list[dict]:
        """Get accumulated persistent effects."""
        effects_path = self.memory_dir / room_id / "persistent_effects.json"
        if not effects_path.exists():
            return []
        try:
            with open(effects_path, encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, FileNotFoundError):
            return []

    def _update_persistent_effects(self, room_id: str, new_effects: list[dict]) -> None:
        """Merge new persistent effects with existing ones."""
        existing = self.get_persistent_effects(room_id)

        # Simple merge: append new effects, deduplicate by note content
        seen_notes = {e.get("note", "") for e in existing}
        for effect in new_effects:
            note = effect.get("note", "")
            if note and note not in seen_notes:
                existing.append(effect)
                seen_notes.add(note)

        effects_path = self.memory_dir / room_id / "persistent_effects.json"
        effects_path.parent.mkdir(parents=True, exist_ok=True)
        with open(effects_path, "w", encoding="utf-8") as f:
            json.dump(existing, f, ensure_ascii=False, indent=2)

    def build_epoch_summary(self, room_id: str) -> str:
        """Build a compact summary of persistent effects for LLM context."""
        effects = self.get_persistent_effects(room_id)
        if not effects:
            return "无持续性效应。"
        lines = []
        for e in effects:
            note = e.get("note", "")
            if note:
                lines.append(f"- {note}")
        return "\n".join(lines)

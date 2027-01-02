"""Deterministic quarterly receipts and read-only narrative projections."""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from histrategy_engine.world import WorldState

RECEIPT_KEY = "settlement_receipt"
RECEIPT_SCHEMA = 2


def npc_settlement_memory(receipt, faction_id):
    """Participants know their own battles, exposure losses and public transfers."""
    receipt = receipt or {}
    battles = [
        battle for battle in receipt.get("battles", [])
        if faction_id in (battle.get("attacker"), battle.get("defender"))
        or any(row.get("faction") == faction_id for row in battle.get("allied_defender_losses", []))
    ]
    diplomacy = [
        event for event in receipt.get("diplomatic_events", [])
        if faction_id in (event.get("source"), event.get("target"))
        or event.get("type") in ("regional_submission", "regional_submission_pending", "regional_submission_cancelled")
    ]
    return {
        "battles": battles,
        "campaign_losses": [event for event in receipt.get("campaign_losses", [])
                            if event.get("faction") == faction_id],
        "territory_changes": receipt.get("captures", []),
        "diplomatic_events": diplomacy,
    }


def ownership_snapshot(world_state: WorldState) -> dict[str, str]:
    """Return the authoritative territory owner map without inferring missing owners."""
    return {tid: str(getattr(territory, "owner_id", "") or "") for tid, territory in world_state.territories.items()}


def territory_troop_snapshot(world_state: WorldState) -> dict[str, dict[str, int]]:
    """Count the owner's stationed and mobile troops at every territory."""
    snapshot = {tid: {"garrison": 0, "field_troops": 0} for tid in world_state.territories}
    for army in world_state.armies.values():
        territory = world_state.territories.get(army.location)
        if not territory or territory.owner_id != army.faction_id:
            continue
        city = snapshot[army.location]
        city["garrison"] += army.stationed_garrison
        city["field_troops"] += army.total_troops - army.stationed_garrison
    return snapshot


def replay_map_from_receipt(receipt: dict, hidden_factions: set[str]) -> dict:
    """Project saved, observable map facts without exposing raw command outcomes."""
    troop_snapshots = receipt.get("territory_troops") or {}

    def snapshot(owners_key: str, troops_key: str) -> dict:
        saved = receipt.get(owners_key)
        owners = {
            tid: faction for tid, faction in saved.items()
            if isinstance(faction, str) and faction not in hidden_factions
        } if isinstance(saved, dict) else None
        saved_troops = troop_snapshots.get(troops_key)
        troops = {
            tid: {"garrison": counts["garrison"], "field_troops": counts["field_troops"]}
            for tid, counts in saved_troops.items()
            if tid in owners and isinstance(counts, dict)
            and all(type(counts.get(key)) is int and counts[key] >= 0 for key in ("garrison", "field_troops"))
        } if isinstance(saved_troops, dict) and owners is not None else None
        return {"owners": owners, "troops": troops}

    movements = []
    for outcome in receipt.get("command_outcomes") or []:
        if not isinstance(outcome, dict) or outcome.get("success") is not True:
            continue
        if outcome.get("command_type") not in {"move", "attack", "defend", "withdraw"}:
            continue
        faction, path = outcome.get("faction_id"), outcome.get("path")
        if not isinstance(faction, str) or not faction or faction in hidden_factions:
            continue
        if not isinstance(path, list) or len(path) < 2 or not all(isinstance(tid, str) and tid for tid in path):
            continue
        if path[0] != outcome.get("from") or path[-1] != outcome.get("to") or path[0] == path[-1]:
            continue
        arrived = outcome.get("arrived_troops")
        if type(arrived) is not int or arrived < 0:
            continue
        movements.append({"faction": faction, "path": path, "arrived_troops": arrived})
    return {
        "before": snapshot("before_owners", "before"),
        "after": snapshot("final_owners", "after"),
        "movements": movements,
    }


def _battle_value(battle, key, default=None):
    return battle.get(key, default) if isinstance(battle, dict) else getattr(battle, key, default)


def build_settlement_receipt(
    world_state: WorldState,
    quarter_turn: int,
    before_owners: dict[str, str],
    macro_delta: dict | None = None,
    baseline=None,
    applied_summary: dict | None = None,
    *,
    state_deltas: dict | None = None,
) -> dict:
    """Build settlement facts from the post-applier world, never model outcome prose."""
    after = ownership_snapshot(world_state)
    before = {tid: str(before_owners.get(tid, "")) for tid in after}
    battles = []
    blocked = []
    baseline_battles = getattr(baseline, "battles", None) or []
    for index, combat in enumerate(baseline_battles):
        location = str(getattr(combat, "location", "") or "")
        attacker = str(getattr(combat, "attacker_id", "") or "")
        defender = str(getattr(combat, "defender_id", "") or before.get(location, ""))
        captured = bool(location and after.get(location) == attacker and before.get(location) != attacker)
        attacker_losses = int(sum((getattr(combat, "attacker_casualties", {}) or {}).values()))
        defender_losses = int(sum((getattr(combat, "defender_casualties", {}) or {}).values()))
        support_losses = getattr(combat, "defender_support_casualties", {}) or {}
        support_factions = getattr(combat, "defender_support_factions", {}) or {}
        entry = {
            "index": index,
            "location": location,
            "attacker": attacker,
            "defender": defender,
            "captured": captured,
            "status": "capture" if captured else "fought_without_capture",
            "reason": "baseline_settlement",
            "combat_result": getattr(getattr(combat, "result", None), "name", None),
            "attacker_losses": max(0, attacker_losses),
            "defender_losses": max(0, defender_losses),
            "allied_defender_losses": [
                {"faction": support_factions[aid], "troops_lost": sum(losses.values())}
                for aid, losses in support_losses.items()
            ],
        }
        battles.append(entry)
        if not captured:
            blocked.append(entry)
    baseline_battle_count = len(battles)
    macro_battles = (macro_delta or {}).get("battle_results")
    if macro_battles is None:
        # V3 exposes battle_overrides rather than battle_results. Project both
        # schemas into the same receipt without mutating the model payload.
        macro_battles = (macro_delta or {}).get("battle_overrides", [])
    for index, battle in enumerate(macro_battles, start=len(battles)):
        location = str(_battle_value(battle, "location", "") or "")
        attacker = str(
            _battle_value(battle, "attacker", "") or _battle_value(battle, "attacker_id", "") or after.get(location, "")
        )
        defender = str(
            _battle_value(battle, "defender", "")
            or _battle_value(battle, "defender_faction", "")
            or _battle_value(battle, "defender_id", "")
            or before.get(location, "")
        )
        settled = _battle_value(battle, "settled", {}) or {}
        captured = bool(
            location
            and attacker
            and attacker != before.get(location, "")
            and after.get(location) == attacker
            and attacker in world_state.factions
            and settled.get("captured", True)
        )
        reason = str(settled.get("reason") or ("ownership_changed" if captured else "defense_held"))
        entry = {
            "index": index,
            "location": location,
            "attacker": attacker,
            "defender": defender,
            "captured": captured,
            "status": "capture" if captured else (
                "fought_without_capture" if reason in {"insufficient_power", "defense_held"} else "blocked"
            ),
            "reason": reason,
            "attacker_losses": max(0, int(settled.get("attacker_losses", 0) or 0)),
            "defender_losses": max(0, int(settled.get("defender_losses", 0) or 0)),
        }
        order_check = _battle_value(battle, "order_check")
        if order_check is not None:
            entry["order_check"] = deepcopy(order_check)
        graph_check = _battle_value(battle, "graph_check")
        if graph_check is not None:
            entry["graph_check"] = deepcopy(graph_check)
        battles.append(entry)
        if not captured:
            blocked.append(entry)

    # Ownership differences also cover captures made by the deterministic baseline.
    captures = [
        {"territory": tid, "attacker": owner, "defender": before[tid]}
        for tid, owner in after.items()
        if owner and owner != before[tid]
    ]
    faction_owners = {
        fid: sorted(tid for tid, owner in after.items() if owner == fid)
        for fid, faction in world_state.factions.items()
        if getattr(faction, "is_active", True)
    }
    faction_states = {
        fid: {
            "strength": getattr(faction, "strength_actual", 0),
            "treasury": getattr(faction, "treasury", 0),
            "food": getattr(faction, "food", 0),
            "morale": getattr(faction, "morale_actual", 50),
            "population": getattr(faction, "population", 0),
        }
        for fid, faction in world_state.factions.items()
        if getattr(faction, "is_active", True)
    }
    baseline_losses = sum(item["attacker_losses"] + item["defender_losses"]
                          + sum(e["troops_lost"] for e in item["allied_defender_losses"])
                          for item in battles[:baseline_battle_count])
    campaign_losses = getattr(baseline, "campaign_losses", []) or []
    return {
        "schema": RECEIPT_SCHEMA,
        "quarter_turn": quarter_turn,
        "before_owners": dict(sorted(before.items())),
        "captures": sorted(captures, key=lambda item: item["territory"]),
        "failed_captures": blocked,
        "battles": battles,
        "casualties": {
            "troops_lost": max(0, int((applied_summary or {}).get("troops_lost", 0) or 0))
            + baseline_losses + sum(e["troops_lost"] for e in campaign_losses),
        },
        "final_owners": dict(sorted(after.items())),
        "faction_owners": {fid: faction_owners[fid] for fid in sorted(faction_owners)},
        "faction_states": faction_states,
        "state_deltas": deepcopy(state_deltas or {}),
        "policy_events": deepcopy(getattr(baseline, "policy_events", []) or []),
        "diplomatic_events": deepcopy(getattr(baseline, "diplomatic_events", []) or []),
        "campaign_losses": deepcopy(campaign_losses),
        "command_outcomes": deepcopy(getattr(baseline, "command_outcomes", []) or []),
    }



def summarize_command_execution(receipt, commands_by_faction, decisions, parse_warnings):
    """Summarize actual V2 command receipts, keeping parser drops and absent receipts visible."""

    def count_orders(commands):
        return sum((c.get("type") if isinstance(c, dict) else c.type) != "rest" for c in commands or [])

    outcomes = [
        *receipt.get("command_outcomes", []),
        *(e for e in receipt.get("policy_events", []) if e.get("action")),
    ]
    fields = ("submitted", "accepted", "rejected", "unchanged", "missing_receipt",
              "prevalidation_dropped", "parse_warnings")
    by_faction = {}
    for actor, decision in decisions.items():
        submitted = count_orders(commands_by_faction.get(actor, []))
        rows = [o for o in outcomes if o.get("faction", o.get("faction_id")) == actor
                and o.get("action", o.get("command_type")) != "rest"]
        rejected = [o for o in rows if o.get("status") == "rejected" or o.get("success") is False]
        accepted = [o for o in rows if o not in rejected and (
            o.get("status") in {"applied", "unchanged", "enacted", "revoked"} or o.get("success") is True
        )]
        summary = {
            "source": decision.source, "submitted": submitted, "accepted": len(accepted), "rejected": len(rejected),
            "unchanged": sum(o.get("status") == "unchanged" for o in accepted),
            "missing_receipt": max(0, submitted - len(accepted) - len(rejected)),
            "prevalidation_dropped": max(0, count_orders(decision.commands) - submitted),
            "parse_warnings": len(parse_warnings.get(actor, [])),
            "rejection_reasons": dict(Counter(o.get("reason") or "unspecified" for o in rejected)),
            "rejection_actions": dict(Counter(o.get("action", o.get("command_type", "unknown")) for o in rejected)),
        }
        by_faction[actor] = summary

    def aggregate(rows):
        totals = {field: sum(row[field] for row in rows) for field in fields}
        observed = totals["accepted"] + totals["rejected"]
        totals["rejection_rate"] = totals["rejected"] / observed if observed else None
        return totals

    for summary in by_faction.values():
        observed = summary["accepted"] + summary["rejected"]
        summary["rejection_rate"] = summary["rejected"] / observed if observed else None
    return {
        "schema_version": 1, "total": aggregate(by_faction.values()), "by_faction": by_faction,
        "by_source": {
            "human": aggregate([row for row in by_faction.values() if row["source"] == "human"]),
            "npc": aggregate([row for row in by_faction.values() if row["source"] != "human"]),
        },
    }

def receipt_narrative_facts(receipt: dict, world_state: WorldState | None = None, is_en: bool = False) -> dict:
    """Project a receipt into bounded state facts, excluding all model narrative strings."""
    facts = {
        "quarter_turn": receipt.get("quarter_turn"),
        "captures": list(receipt.get("captures", [])),
        "failed_captures": list(receipt.get("failed_captures", [])),
        "battles": list(receipt.get("battles", [])),
        "casualties": dict(receipt.get("casualties", {})),
        "final_owners": dict(receipt.get("final_owners", {})),
        "faction_owners": {fid: list(owned) for fid, owned in receipt.get("faction_owners", {}).items()},
        "faction_states": {fid: dict(state) for fid, state in receipt.get("faction_states", {}).items()},
        "state_deltas": deepcopy(receipt.get("state_deltas", {})),
        "policy_events": deepcopy(receipt.get("policy_events", [])),
        "command_outcomes": deepcopy(receipt.get("command_outcomes", [])),
    }
    if "narrative_evidence" in receipt:
        facts["narrative_evidence"] = deepcopy(receipt["narrative_evidence"])
    if world_state is not None:
        for fid, faction in world_state.factions.items():
            if not getattr(faction, "is_active", True):
                continue
            facts["faction_states"].setdefault(
                fid,
                {
                    "strength": getattr(faction, "strength_actual", 0),
                    "treasury": getattr(faction, "treasury", 0),
                    "food": getattr(faction, "food", 0),
                    "morale": getattr(faction, "morale_actual", 50),
                },
            )
    return deepcopy(facts)


def render_receipt_section(receipt: dict | None, world_state: WorldState | None = None, is_en: bool = False,
                           *, changes_only: bool = False) -> str:
    """Render settled events; optionally omit the full ownership inventory for prompts."""
    if not receipt:
        return ""
    from ..llm.narrative_names import faction_display_name, territory_display_name

    def faction_name(fid):
        return faction_display_name(fid, world_state, is_en)

    def territory_name(tid):
        return territory_display_name(tid, world_state, is_en)

    lines = ["## Settlement receipt (authoritative)" if is_en else "## 本季结算实录（权威）"]
    if changes_only:
        before = receipt.get("before_owners", {})
        after = receipt.get("final_owners", {})
        changes = [(tid, before[tid], owner) for tid, owner in sorted(after.items())
                   if tid in before and before[tid] != owner]
        for tid, old, new in changes:
            old_name = faction_name(old) if old else ("unowned" if is_en else "无主")
            new_name = faction_name(new) if new else ("unowned" if is_en else "无主")
            label = "Ownership changed" if is_en else "归属变更"
            lines.append(f"- {label}: {territory_name(tid)}: {old_name} → {new_name}")
        if not changes and before and after and before.keys() == after.keys():
            lines.append("- No ownership changes." if is_en else "- 本季无城池归属变更。")
    else:
        submissions = {tid for event in receipt.get("diplomatic_events", [])
                       if event["type"] == "regional_submission" for tid in event["territories"]}
        for capture in receipt.get("captures", []):
            if capture["territory"] in submissions:
                continue
            if is_en:
                lines.append(
                    f"- CAPTURE: {faction_name(capture['attacker'])} took {territory_name(capture['territory'])} "
                    f"from {faction_name(capture['defender']) or 'unknown'}."
                )
            else:
                lines.append(
                    f"- 攻城：{faction_name(capture['attacker'])} 攻克 {territory_name(capture['territory'])}，"
                    f"原属{faction_name(capture['defender']) or '未知'}。"
                )
    for battle in receipt.get("failed_captures", []):
        access_failures = {
            "no_confirmed_attack": ("没有匹配的已提交进攻命令", "no matching submitted attack order"),
            "attack_already_settled": ("本回合该进攻已结算", "attack already settled this turn"),
            "attack_did_not_arrive": ("进攻部队未抵达目标", "attacking force did not reach the target"),
            "stale_attack_order": ("进攻命令的目标归属已变化", "attack order no longer matches ownership"),
            "invalid_source": ("出发地已不属己方", "source is no longer owned"),
            "not_adjacent": ("没有符合规则的进攻连接", "no eligible attack connection"),
            "already_owned": ("目标已属己方", "target is already owned"),
            "defender_not_owner": ("守军与当前归属不符", "defender does not own the target"),
            "invalid_location": ("目标不在当前地图", "target is absent from the map"),
        }
        if battle["reason"] in access_failures:
            why = access_failures[battle["reason"]][1 if is_en else 0]
            if is_en:
                lines.append(
                    f"- BATTLE REJECTED: {territory_name(battle['location'])}: {why}; no battle losses applied."
                )
            else:
                lines.append(f"- 战斗未执行：{territory_name(battle['location'])}，{why}；本次未扣战损。")
            continue
        if is_en:
            final_owner = faction_name(receipt["final_owners"].get(battle["location"], "")) or "unknown"
            lines.append(
                f"- CAPTURE BLOCKED: {faction_name(battle['attacker'])} did not take "
                f"{territory_name(battle['location'])}; it remains with {final_owner} "
                f"({battle['reason']})."
            )
        else:
            final_owner = faction_name(receipt["final_owners"].get(battle["location"], "")) or "未知"
            lines.append(
                f"- 攻城未果：{faction_name(battle['attacker'])} 未能攻克 {territory_name(battle['location'])}，"
                f"此地仍属{final_owner}（{battle['reason']}）。"
            )
    for battle in receipt.get("battles", []):
        for support in battle.get("allied_defender_losses", []):
            actor, city = faction_name(support["faction"]), territory_name(battle["location"])
            count = support["troops_lost"]
            lines.append(f"- Allied defense: {actor} joined the defense of {city}, losing {count:,} troops."
                         if is_en else f"- 盟军协防：{actor}参与{city}防御，战损{count:,}人。")
    failures = {
        "invalid_source": ("出发地不属己方", "Source is not owned"),
        "no_army_at_source": ("出发地没有可用部队", "No troops at source"),
        "insufficient_troops": ("指定兵力不足", "Insufficient troops"),
        "invalid_amount": ("调兵数量无效", "Invalid troop amount"),
        "invalid_unit_type": ("兵种无效", "Invalid unit type"),
        "invalid_command": ("命令校验失败", "Invalid command"),
        "unsupported_action": ("当前引擎不支持此命令", "Unsupported action"),
        "unsupported_diplomatic_action": ("当前引擎不支持此外交行动", "Unsupported diplomatic action"),
        "unsafe_withdrawal_destination": ("撤军目的地不安全", "Unsafe withdrawal destination"),
        "withdrawal_route_unavailable": ("未找到可撤军路线", "No available withdrawal route"),
        "alliance_rejected": ("结盟未获接受", "Alliance rejected"),
        "无法到达目的地": ("无法到达目的地", "No route to destination"),
        "route_blocked": ("沿途守军或关隘阻断通路", "Route blocked by hostile troops or a controlled crossing"),
        "quarter_travel_limit": ("本季度行军时间不足", "Insufficient travel time this quarter"),
    }
    for outcome in receipt.get("command_outcomes", []):
        if outcome.get("success") is False:
            reason = outcome.get("reason", "invalid_command")
            why = failures.get(reason, (reason, reason))[int(is_en)]
            action = outcome.get("command_type", "")
            label = "Order rejected" if is_en else "命令未执行"
            lines.append(f"- {label}: {faction_name(outcome.get('faction_id', ''))} {action}: {why}")
        elif outcome.get("command_type") == "withdraw":
            faction = faction_name(outcome["faction_id"])
            source = territory_name(outcome["from"])
            destination = territory_name(outcome["to"])
            count = outcome.get("arrived_troops", outcome.get("amount", 0))
            spent = outcome.get("march_food_spent", 0)
            losses = outcome.get("march_troops_lost", 0)
            if is_en:
                lines.append(f"- Withdrawal: {faction} recalled troops from {source} to {destination}, "
                             f"{count:,} arrived, extra grain {spent}, march losses {losses:,}.")
            else:
                lines.append(f"- 撤军：{faction}从{source}撤至{destination}，抵达{count:,}人，"
                             f"额外粮耗{spent}，行军减员{losses:,}人。")
        elif outcome.get("travel_days"):
            faction = faction_name(outcome["faction_id"])
            route = " → ".join(territory_name(tid) for tid in outcome["path"])
            days = outcome["travel_days"]
            food = outcome["march_food_spent"]
            required = outcome["food_required"]
            losses = outcome["march_troops_lost"]
            if is_en:
                lines.append(f"- March: {faction} {route}, {days:g} days, extra grain {food}/{required} t, "
                             f"troops lost {losses:,}.")
            else:
                lines.append(f"- 行军：{faction} {route}，耗时 {days:g} 天，额外粮耗 {food}/{required} 吨，"
                             f"减员 {losses:,} 人。")
            if outcome.get("reason") == "quarter_travel_limit":
                target = territory_name(outcome["requested_destination"])
                lines.append(f"- Remaining destination: {target}." if is_en else f"- 本季尚未到达 {target}。")
    for event in receipt.get("campaign_losses", []):
        actor, city, losses = faction_name(event["faction"]), territory_name(event["territory"]), event["troops_lost"]
        lines.append(f"- Southern campaign disease: {actor} lost {losses:,} troops at {city}."
                     if is_en else f"- 水土不服：{actor}在{city}因疾疫减员{losses:,}人。")
    for event in receipt.get("diplomatic_events", []):
        if event["type"] == "regional_influence":
            observer, candidate = faction_name(event["source"]), faction_name(event["target"])
            delta = event["relation_delta"]
            lines.append(f"- Regional relations: {observer} toward {candidate} {delta:+d}."
                         if is_en else f"- 地方外交：{observer}对{candidate}的好感{delta:+d}。")
        elif event["type"] == "regional_submission_pending":
            owner, candidate = faction_name(event["source"]), faction_name(event["target"])
            cities = ", ".join(territory_name(tid) for tid in event["territories"])
            lines.append(f"- Political pledge: {owner}'s {cities} seek incorporation into {candidate}; "
                         "negotiation remains."
                         if is_en else f"- 归附意向：{owner}的{cities}愿归附{candidate}，待后续外交接管。")
        elif event["type"] == "regional_submission_cancelled":
            owner, candidate = faction_name(event["source"]), faction_name(event["target"])
            lines.append(f"- Political pledge cancelled: {owner} withdrew its pledge to {candidate}."
                         if is_en else f"- 归附意向取消：{owner}撤回对{candidate}的归附意向。")
        elif event["type"] == "regional_submission":
            owner, candidate = faction_name(event["source"]), faction_name(event["target"])
            cities = ", ".join(territory_name(tid) for tid in event["territories"])
            troops = event["troops"]
            lines.append(f"- Political submission: {owner} ceded {cities} and {troops:,} troops to {candidate}."
                         if is_en else f"- 政治归附：{owner}的{cities}及{troops:,}名将士归附{candidate}。")
    policy_events = receipt.get("policy_events", [])
    if policy_events:
        from histrategy_engine.policies import POLICY_CATALOG

        statuses = {
            "enacted": ("颁行", "Enacted"), "revoked": ("废止", "Repealed"),
            "expired": ("到期", "Expired"), "rejected": ("未执行", "Rejected"),
            "production": ("政策产出", "Policy production"), "applied": ("政策生效", "Policy effects"),
        }
        reasons = {
            "unknown_policy": ("没有此项政策", "Unknown policy"),
            "insufficient_treasury": ("资金不足", "Insufficient treasury"),
            "conflicting_policy_repeal_first": ("须先废止冲突政策", "Repeal the conflicting policy first"),
            "policy_already_active": ("政策已生效", "Policy already active"),
            "policy_not_active": ("政策尚未生效", "Policy is not active"),
            "faction_not_settled": ("该势力不参与结算", "Faction does not participate in settlement"),
            "policy_requires_territory": ("需要领地", "Requires territory"),
            "policy_not_available_in_scenario": ("本剧本不适用", "Unavailable in this scenario"),
            "invalid_policy_parameters": ("政策参数无效", "Invalid policy parameters"),
        }
        for event in policy_events:
            definition = POLICY_CATALOG.get(event.get("policy_id", ""))
            name = (definition.name_en if is_en else definition.name) if definition else ""
            status = statuses.get(event.get("status"), ("政策", "Policy"))[int(is_en)]
            details = []
            for key, labels in (("food_delta", ("粮食", "Food")), ("treasury_delta", ("库金", "Treasury")),
                                ("morale_delta", ("民心", "Public support"))):
                if event.get(key):
                    details.append(f"{labels[int(is_en)]} {event[key]:+,.0f}")
            if event.get("reason") in reasons:
                details.append(reasons[event["reason"]][int(is_en)])
            lines.append(f"- {faction_name(event['faction_id'])}: {status} {name}" +
                         (f" ({'; '.join(details)})" if details else ""))
    if not changes_only:
        for fid, owned in receipt.get("faction_owners", {}).items():
            names = ", ".join(territory_name(tid) for tid in owned)
            if is_en:
                lines.append(f"- FINAL OWNERSHIP: {faction_name(fid)}: {names or 'no territories'}.")
            else:
                lines.append(f"- 最终归属：{faction_name(fid)}：{names or '无领地'}。")
    return "\n".join(lines)

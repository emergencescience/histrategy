"""Freeze bounded, observed changes for narrative generation, never model claims."""
from __future__ import annotations

import json


def snapshot(ws):
    return {
        fid: {
            "active": f.is_active, "allies": set(f.allies), "relations": dict(f.relations),
            "tax_rate": f.tax_rate, "food": f.food, "treasury": f.treasury,
            "morale": f.morale_actual, "strength": f.strength_actual,
        }
        for fid, f in ws.factions.items()
    }


def continuity(room_id, quarter):
    """Read only earlier committed receipts; no generated prose or future turns."""
    from histrategy.db.models import get_quarter_turns

    rows = get_quarter_turns(room_id, limit=2)
    history = []
    for row in reversed(rows):
        if row["quarter_number"] >= quarter:
            continue
        delta = row.get("macro_delta") or {}
        if isinstance(delta, str):
            delta = json.loads(delta)
        receipt = delta.get("settlement_receipt") or {}
        if receipt:
            history.append({
                "quarter": row["quarter_number"], "year": row["year"], "season": row["season"],
                "captures": receipt.get("captures", [])[:8],
                "diplomacy": receipt.get("narrative_evidence", {}).get("diplomacy", [])[:8],
            })
    return history


def collect(ws, before, owners_before, baseline, *, morale_threshold=None, prior=None, npc_outcomes=None,
            development_before=None, penalty_plans=None):
    after = snapshot(ws)
    diplomacy = []
    crises = []
    policies = []
    for fid, old in before.items():
        new = after.get(fid)
        if not new or not old["active"]:
            continue
        for target in sorted(set(old["relations"]) | set(new["relations"]) | old["allies"] | new["allies"]):
            if target == fid:
                continue
            a, b = old["relations"].get(target, 0), new["relations"].get(target, 0)
            was, now = target in old["allies"], target in new["allies"]
            if was != now or abs(b - a) >= 20 or (a < 0 <= b or b < 0 <= a):
                diplomacy.append({"faction": fid, "target": target, "before": a, "after": b,
                                  "allied_before": was, "allied_after": now})
        for field in ("food", "treasury", "strength"):
            if old[field] > 0 >= new[field]:
                crises.append({"faction": fid, "kind": field + "_depleted"})
        if morale_threshold is not None and old["morale"] > morale_threshold >= new["morale"]:
            crises.append({"faction": fid, "kind": "critical_morale", "value": new["morale"]})
        if not new["active"]:
            crises.append({"faction": fid, "kind": "eliminated"})
        if fid in owners_before.values() and not any(t.owner_id == fid for t in ws.territories.values()):
            crises.append({"faction": fid, "kind": "last_territory_lost"})
        if old["tax_rate"] != new["tax_rate"]:
            policies.append({"faction": fid, "kind": "tax_rate", "before": old["tax_rate"], "after": new["tax_rate"]})
    for tid, old in (development_before or {}).items():
        t = ws.territories.get(tid)
        if t and abs(t.development - old) >= 5:
            policies.append({"kind": "development", "territory": tid, "before": old, "after": t.development})
    penalties = [
        {"faction": fid, "losses": [{"reason": reason, "amount": amount} for reason, amount in plan.losses],
         "morale_before": plan.before_morale, "morale_after": plan.after_morale,
         "morale_delta": plan.after_morale - plan.before_morale}
        for fid, plan in (penalty_plans or {}).items() if plan.losses or plan.after_morale != plan.before_morale
    ]
    climate = [
        {"territory": tid, "event": getattr(event, "value", event)}
        for tid, event in (getattr(baseline, "climate_events", {}) or {}).items()
        if getattr(event, "value", event) in {"drought", "flood", "pestilence", "bumper_harvest", "cold_wave"}
    ]
    for fid, changes in (getattr(baseline, "resource_changes", {}) or {}).items():
        if changes.get("famine_occurred"):
            crises.append({"faction": fid, "kind": "famine"})
    characters = [
        {key: event[key] for key in ("type", "character_id", "new_faction", "delta") if key in event}
        for event in (getattr(baseline, "character_events", []) or [])
        if event.get("type") == "defection"
        or (event.get("type") in {"loyalty_change", "loyalty_impact"} and abs(event.get("delta", 0)) >= 10)
    ]
    return {
        "commands": list(getattr(baseline, "command_outcomes", []) or []) + list(npc_outcomes or []),
        "diplomacy": diplomacy, "crises": crises, "policies": policies,
        "climate": climate, "characters": characters, "continuity": prior or [], "penalties": penalties,
        "negotiations": [
            {key: event[key] for key in ("type", "source", "target") if key in event}
            for event in (getattr(baseline, "diplomatic_events", []) or [])
        ],
    }

#!/usr/bin/env python3
"""Opt-in live single-player audit, always using an isolated SQLite database.

PYTHONPATH=.:histrategy-engine/src .venv/bin/python scripts/e2e_v2_aggressive.py \
    --env-file .env --faction cao --turns 6 --output /tmp/v2-audit.json

Sends test state to the configured model and incurs provider charges. Never runs
on import or reads production database settings. Output contains no credentials.
"""

from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import threading


def parse_json(value):
    return json.loads(value) if isinstance(value, str) else value


def run(args):
    if args.env_file:
        for line in Path(args.env_file).read_text().splitlines():
            if "=" not in line or line.lstrip().startswith("#"):
                continue
            key, value = line.split("=", 1)
            if key.strip() in {"OPENAI_API_KEY", "OPENAI_API_BASE", "OPENAI_API_MODEL"}:
                values = shlex.split(value)
                os.environ[key.strip()] = values[0] if values else ""
    if not all(os.environ.get(k) for k in ("OPENAI_API_KEY", "OPENAI_API_BASE", "OPENAI_API_MODEL")):
        raise RuntimeError("Configure OPENAI_API_* or pass --env-file; no offline fallback in this live audit")
    fd, database = tempfile.mkstemp(prefix="histrategy-v2-audit-", suffix=".db")
    os.close(fd)
    os.environ["HISTRATEGY_DATABASE_URL"] = "sqlite:///" + database
    os.environ["HISTRATEGY_ENGINE"] = "v2"
    from fastapi.testclient import TestClient
    from histrategy.db.connection import execute
    from histrategy.db.models import _serialize_world_state, get_quarter_turns
    from histrategy.server.api import create_app
    from histrategy.server.room_manager import _get_room

    phase = "startup"
    calls = Counter()
    lock = threading.Lock()

    def profile(frame, event, arg):
        if event == "call":
            module = frame.f_globals.get("__name__", "")
            if module.startswith("histrategy_engine."):
                with lock:
                    calls[(phase, module + "." + frame.f_code.co_name)] += 1

    previous, previous_thread = sys.getprofile(), threading.getprofile()
    sys.setprofile(profile)
    threading.setprofile(profile)
    report = {
        "engine": "v2",
        "database": database,
        "faction": args.faction,
        "turns": [],
        "errors": [],
        "passed": False,
        "turn_advancement_passed": False,
    }
    output = Path(args.output)

    def save():
        with lock:
            report["calls"] = [{"phase": p, "function": f, "count": n} for (p, f), n in sorted(calls.items())]
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary = output.with_suffix(output.suffix + ".tmp")
        temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str))
        temporary.replace(output)

    try:
        with TestClient(create_app()) as client:
            start = client.post(
                "/api/single-player/start", json={"scenario": "three-kingdoms", "faction": args.faction, "lang": "zh"}
            ).json()
            report["start"] = start
            if not start.get("game_id"):
                raise RuntimeError(start)
            rid = report["room_id"] = start["game_id"]
            for i in range(1, args.turns + 1):
                phase = f"turn_{i}"
                before = _get_room(rid)
                if not before.world_state.factions[args.faction].is_active:
                    report["stopping_reason"] = "player_eliminated"
                    break
                goal = (
                    "主动进攻非盟友的相邻城池。先集中相邻己方城市已经驻扎的部队，再集中优势兵力进攻。"
                    "投入兵力必须符合实际出发地的兵种与人数，不能把全国总兵力当作当地驻军，"
                    "也不能依靠本季尚未完成的征兵。保留必要守军；若不可行，请明确说明约束。"
                )
                entry = {
                    "index": i,
                    "goal": goal,
                    "before_quarter": before.quarter_number,
                    "before": _serialize_world_state(before.world_state),
                    "advisor_attempts": [],
                }
                report["turns"].append(entry)
                cards = None
                for attempt in range(args.advisor_attempts):
                    print(f"LIVE turn={i} council attempt={attempt + 1}", flush=True)
                    with client.stream(
                        "POST",
                        f"/api/rooms/{rid}/advisor-stream",
                        json={"faction_id": args.faction, "lang": "zh", "goal": goal},
                    ) as response:
                        frames = [
                            json.loads(line[6:])
                            for line in response.iter_lines()
                            if line.startswith("data: ") and line[6:] != "[DONE]"
                        ]
                    entry["advisor_attempts"].append(frames)
                    save()
                    cards = next((f for f in frames if isinstance(f, dict) and f.get("type") == "strategies"), None)
                    if cards:
                        break
                if not cards:
                    raise RuntimeError(f"Council failed on turn {i}; see recorded attempts")
                choices = cards["strategies"] + ([cards["custom"]] if cards.get("custom") else [])
                selected = next(
                    (
                        p
                        for p in reversed(choices)
                        if any(c["type"] == "attack" for c in p.get("structured_commands", []))
                    ),
                    cards.get("custom") or choices[0],
                )
                entry["selected"] = selected
                save()
                result = client.post(
                    f"/api/single-player/{rid}/command",
                    json={
                        "decision": goal,
                        "suggestion_id": selected["suggestion_id"],
                        "lang": "zh",
                        "option": "custom" if selected == cards.get("custom") else "direct",
                    },
                ).json()
                entry["result"] = result
                after = _get_room(rid)
                entry["after_quarter"] = after.quarter_number
                entry["after"] = _serialize_world_state(after.world_state)
                entry["persisted_turn"] = get_quarter_turns(rid, limit=1)
                if after.quarter_number != entry["before_quarter"] + 1:
                    raise RuntimeError(result)
                row = entry["persisted_turn"][0]
                baseline = parse_json(row["baseline_result"]) or {}
                if "parsed_commands" not in baseline or "command_outcomes" not in baseline:
                    raise RuntimeError(f"Baseline did not execute on turn {i}; quarter advancement is not success")
                decisions = parse_json(row["faction_decisions"]) or {}
                entry["npc_attack_commands"] = [
                    {"faction": fid, "command": c}
                    for fid, decision in decisions.items()
                    if fid != args.faction
                    for c in decision.get("commands", [])
                    if c.get("type") == "attack"
                ]
                entry["ownership_changes"] = [
                    {"territory": tid, "before": old.get("owner_id"), "after": new.get("owner_id")}
                    for tid, old in entry["before"]["territories"].items()
                    if (new := entry["after"]["territories"][tid]).get("owner_id") != old.get("owner_id")
                ]
                entry["battle_count"] = len(baseline.get("battles", []))
                save()
                print(
                    f"LIVE turn={i} settled battles={entry['battle_count']} "
                    f"captures={entry['ownership_changes']} npc_attacks={len(entry['npc_attack_commands'])}",
                    flush=True,
                )
            report["turn_advancement_passed"] = all("after_quarter" in t for t in report["turns"])
            report["combat_exercised"] = any(t.get("battle_count") for t in report["turns"])
            report["city_changed_hands"] = any(t.get("ownership_changes") for t in report["turns"])
            report["npc_attacks_observed"] = any(t.get("npc_attack_commands") for t in report["turns"])
            report["passed"] = (
                len(report["turns"]) == args.turns and report["turn_advancement_passed"] and report["combat_exercised"]
            )
    except BaseException as exc:
        report["errors"].append(str(exc))
        raise
    finally:
        report["llm_calls"] = execute("SELECT call_type,status,faction_id,quarter_number,error FROM llm_call_log")
        save()
        sys.setprofile(previous)
        threading.setprofile(previous_thread)
        print(f"Evidence: {output}", flush=True)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", help="Read only model configuration from this file")
    parser.add_argument("--faction", choices=["shu", "cao", "wu"], default="shu")
    parser.add_argument("--turns", type=int, default=4)
    parser.add_argument("--advisor-attempts", type=int, default=2)
    parser.add_argument("--output", default="/tmp/histrategy-v2-aggressive.json")
    args = parser.parse_args()
    if args.turns < 1 or args.advisor_attempts < 1:
        parser.error("turns and advisor-attempts must be positive")
    return 0 if run(args)["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

"""Service-key-protected game analytics for the Histrategy panel.

Histrategy does not receive or interpret user identities or roles here. The
Orchestrator owns ADMIN authorization and proxies authorized requests with the
shared ``X-Histrategy-Proxy-Key`` service credential. This module only verifies
that service credential and returns game-level aggregates; it does not analyze
players or persist access-audit records.

Room drill-down returns a stable SHA-256 prefix of the room id and numeric game
metrics. It never selects or returns ``host_user_id``, slot occupants,
narratives, faction decisions, or LLM prompts/responses.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import json
import os
from typing import Any


def require_proxy_key(supplied_key: str = "") -> None:
    """Reject requests unless the shared Orchestrator service key is configured and matches."""
    configured_key = os.environ.get("HISTRATEGY_PROXY_KEY", "")
    if not configured_key.strip() or not supplied_key:
        _forbidden()

    # Compare bytes to handle non-ASCII input safely while preserving a
    # constant-time comparison for all supplied values.
    if not hmac.compare_digest(supplied_key.encode("utf-8"), configured_key.encode("utf-8")):
        _forbidden()


def _forbidden() -> None:
    from fastapi import HTTPException

    raise HTTPException(
        status_code=403,
        detail="Valid Histrategy proxy service key required",
    )


def redact_room_ref(room_id: str) -> str:
    """Stable, non-reversible room reference safe to show in dashboards."""
    return hashlib.sha256(room_id.encode("utf-8")).hexdigest()[:12]


def _percentile(sorted_values: list[float], pct: float) -> float | None:
    """Linear-interpolation percentile (same convention as numpy's default)."""
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    low = int(rank)
    high = min(low + 1, len(sorted_values) - 1)
    frac = rank - low
    return float(sorted_values[low] + (sorted_values[high] - sorted_values[low]) * frac)


def _round(value: float | None, digits: int = 1) -> float | None:
    return None if value is None else round(float(value), digits)


def _range_window(days: int) -> tuple[str, list[str]]:
    """Return (cutoff_iso, day_labels) for the last ``days`` UTC days inclusive."""
    days = max(1, min(365, int(days or 30)))
    today = _dt.datetime.now(_dt.timezone.utc).date()
    start = today - _dt.timedelta(days=days - 1)
    labels = [(start + _dt.timedelta(days=i)).isoformat() for i in range(days)]
    return f"{labels[0]}T00:00:00+00:00", labels


def _rows(sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    from histrategy.db.connection import execute

    return execute(sql, params)


def build_overview(days: int = 30) -> dict[str, Any]:
    """Aggregate room, turn, scenario, event, and server-side LLM metrics."""
    cutoff, labels = _range_window(days)

    room_rows = _rows(
        "SELECT substr(created_at, 1, 10) AS day, COUNT(*) AS c FROM game_room "
        "WHERE created_at >= ? GROUP BY day",
        (cutoff,),
    )
    rooms_by_day = {str(row["day"]): int(row["c"]) for row in room_rows}
    turn_rows = _rows(
        "SELECT substr(created_at, 1, 10) AS day, COUNT(*) AS c FROM quarter_turn "
        "WHERE created_at >= ? GROUP BY day",
        (cutoff,),
    )
    turns_by_day = {str(row["day"]): int(row["c"]) for row in turn_rows}

    # Deliberately select only game-level room data; never read host_user_id.
    cohort = _rows(
        "SELECT quarter_number, scenario FROM game_room WHERE created_at >= ?",
        (cutoff,),
    )
    turn_counts = sorted(int(row.get("quarter_number") or 0) for row in cohort)
    rooms_created = len(cohort)

    scenario_map: dict[str, dict[str, Any]] = {}
    for row in cohort:
        name = str(row.get("scenario") or "unknown")
        entry = scenario_map.setdefault(name, {"scenario": name, "rooms": 0, "turns_total": 0})
        entry["rooms"] += 1
        entry["turns_total"] += int(row.get("quarter_number") or 0)
    scenarios = [
        {
            "scenario": entry["scenario"],
            "rooms": entry["rooms"],
            "avg_turns": _round(entry["turns_total"] / entry["rooms"]) if entry["rooms"] else 0.0,
        }
        for entry in sorted(scenario_map.values(), key=lambda item: item["rooms"], reverse=True)
    ]

    active_rows = _rows(
        "SELECT COUNT(DISTINCT room_id) AS c FROM quarter_turn WHERE created_at >= ?",
        (cutoff,),
    )
    active_rooms = int(active_rows[0]["c"]) if active_rows else 0

    event_rows = _rows(
        "SELECT event, COUNT(*) AS c FROM event_tracks WHERE created_at >= ? "
        "GROUP BY event ORDER BY c DESC",
        (cutoff,),
    )
    events = [{"event": str(row["event"]), "count": int(row["c"])} for row in event_rows]

    # Aggregate latency and call counts without selecting room or faction IDs.
    latency_rows = _rows(
        "SELECT latency_ms FROM llm_call_log WHERE created_at >= ? AND latency_ms > 0 "
        "AND status = 'completed'",
        (cutoff,),
    )
    latencies = sorted(int(row["latency_ms"]) for row in latency_rows)
    call_rows = _rows(
        "SELECT COUNT(*) AS c, SUM(CASE WHEN status <> 'completed' THEN 1 ELSE 0 END) AS e "
        "FROM llm_call_log WHERE created_at >= ?",
        (cutoff,),
    )
    total_calls = int(call_rows[0]["c"]) if call_rows else 0
    error_calls = int(call_rows[0]["e"] or 0) if call_rows else 0
    type_rows = _rows(
        "SELECT call_type, COUNT(*) AS c, AVG(latency_ms) AS a FROM llm_call_log "
        "WHERE created_at >= ? AND latency_ms > 0 GROUP BY call_type ORDER BY c DESC LIMIT 10",
        (cutoff,),
    )
    llm_by_type = [
        {
            "call_type": str(row["call_type"]),
            "calls": int(row["c"]),
            "avg_latency_ms": _round(float(row["a"]), 0) if row["a"] is not None else None,
        }
        for row in type_rows
    ]

    return {
        "range_days": len(labels),
        "generated_at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
        "kpis": {
            "rooms_created": rooms_created,
            "active_rooms": active_rooms,
            "total_turns": sum(turns_by_day.values()),
            "avg_turns": _round(sum(turn_counts) / rooms_created, 1) if rooms_created else None,
            "p50_turns": _round(_percentile(turn_counts, 50)),
            "total_events": sum(event["count"] for event in events),
            "llm_calls": total_calls,
            "llm_error_rate": round(error_calls / total_calls, 4) if total_calls else 0.0,
            "llm_p50_ms": _round(_percentile(latencies, 50), 0),
            "llm_p95_ms": _round(_percentile(latencies, 95), 0),
        },
        "daily": {
            "labels": labels,
            "rooms_created": [rooms_by_day.get(day, 0) for day in labels],
            "turns": [turns_by_day.get(day, 0) for day in labels],
        },
        "scenarios": scenarios,
        "events": events,
        "llm": {"by_type": llm_by_type},
        "notes": [
            "Room KPIs cover rooms created inside the selected UTC window; active rooms include older rooms.",
            "LLM latency is server-side llm_call_log.latency_ms for completed calls.",
            "Legacy rows with empty created_at are excluded from ranged queries.",
        ],
    }


def _faction_stats_from_turn(state_changes_raw: Any, baseline_raw: Any) -> dict[str, dict[str, Any]]:
    """Extract per-faction numeric game metrics from a settled turn, defensively."""
    for raw in (state_changes_raw, baseline_raw):
        if not raw:
            continue
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        stats = data.get("faction_stats") or data
        if isinstance(stats, dict) and stats:
            cleaned: dict[str, dict[str, Any]] = {}
            for faction_id, values in stats.items():
                if isinstance(values, dict):
                    cleaned[str(faction_id)] = {
                        str(key): value
                        for key, value in values.items()
                        if isinstance(value, (int, float)) and not isinstance(value, bool)
                    }
            if cleaned:
                return cleaned
    return {}


def build_room_detail(room_id: str) -> dict[str, Any] | None:
    """Return a redacted single-room view with numeric game metrics only."""
    from histrategy.db.connection import execute_one

    # Never select host_user_id or another player/account identifier.
    room = execute_one(
        "SELECT id, scenario, phase, year, season, quarter_number, is_public, "
        "created_at, updated_at FROM game_room WHERE id = ?",
        (room_id,),
    )
    if not room:
        return None

    turns = _rows(
        "SELECT quarter_number, state_changes, baseline_result FROM quarter_turn "
        "WHERE room_id = ? ORDER BY quarter_number ASC",
        (room_id,),
    )
    turn_labels: list[str] = []
    metrics: dict[str, dict[str, list[Any]]] = {}
    for turn in turns:
        quarter = int(turn.get("quarter_number") or 0)
        turn_labels.append(f"Q{quarter}")
        stats = _faction_stats_from_turn(turn.get("state_changes"), turn.get("baseline_result"))
        for faction_id, values in stats.items():
            per_metric = metrics.setdefault(faction_id, {})
            for metric, value in values.items():
                series = per_metric.setdefault(metric, [None] * (len(turn_labels) - 1))
                series.append(value)
        for per_metric in metrics.values():
            for series in per_metric.values():
                while len(series) < len(turn_labels):
                    series.append(None)

    event_rows = _rows(
        "SELECT event, COUNT(*) AS c FROM event_tracks WHERE room_id = ? GROUP BY event ORDER BY c DESC",
        (room_id,),
    )
    return {
        "room_ref": redact_room_ref(room_id),
        "scenario": room.get("scenario") or "",
        "phase": room.get("phase") or "",
        "year": room.get("year"),
        "season": room.get("season") or "",
        "current_quarter": int(room.get("quarter_number") or 0),
        "turns_total": len(turns),
        "is_public": bool(int(room.get("is_public") or 0)),
        "created_at": room.get("created_at") or "",
        "updated_at": room.get("updated_at") or "",
        "turn_labels": turn_labels,
        "metrics": metrics,
        "events": [{"event": str(row["event"]), "count": int(row["c"])} for row in event_rows],
    }

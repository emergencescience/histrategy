"""Admin analytics for the Histrategy web panel (ADMIN-only).

This module backs the ADMIN-only dashboard described in
``histrategy-web/docs/operator-analytics.md``. It deliberately reads only
aggregate tables that already exist:

- ``game_room``       -- room cohorts (created_at, scenario, quarter_number)
- ``quarter_turn``    -- settled turns (activity + per-room drill-down metrics)
- ``event_tracks``    -- UI affordance events (button vs Enter key, etc.)
- ``llm_call_log``    -- server-side LLM latency (already recorded per call)

Latency is intentionally NOT measured on the client: ``LLMAdapter`` times
every call with ``time.perf_counter()`` and persists ``latency_ms``, which is
more accurate than a browser-side ``performance.now()`` reading that also
includes rendering time.

Authorization model
-------------------
The panel is limited to the existing ``ADMIN`` role -- there is no OPERATOR
role. ``UserRole.ADMIN`` (value ``"admin"``) lives in the orchestrator
(``emergence-orchestrator/core/models.py``); this service does not own user
accounts, so the role arrives as a proxy-injected header. Two fail-closed
channels, either of which suffices:

1. Trusted-proxy channel: the orchestrator proxy authenticates the user,
   strips any caller-supplied role header, and injects ``X-User-Id`` plus
   ``X-User-Role`` from the user's actual ``User.roles``. The headers are
   only honoured when the deployment opts in with
   ``HISTRATEGY_OPERATOR_TRUST_PROXY_USER_ID=1`` AND the direct peer is
   loopback/private (``is_trusted_proxy_peer``). A browser that can reach
   this service directly can forge both headers, so without the opt-in (or
   from a public peer) they are ignored. Access requires the role value
   ``admin`` (case-insensitive); a signed-in non-admin is rejected.
2. Internal-token channel: a caller presenting ``X-Operator-Token`` matching
   ``HISTRATEGY_OPERATOR_TOKEN`` (constant-time comparison). This is the
   channel a same-host Portal/standalone deployment uses, where no trusted
   proxy injects identity; the token must be injected server-side by the
   host, never shipped to the browser. The token is a deployment credential,
   not a user role: only the host operator should hold it.

With neither channel configured, every request is rejected (fail closed).
Every successful read is written to ``operator_audit_log``.

Privacy model
-------------
Room drill-down returns only redacted identifiers (SHA-256 prefix of the
room id) and numeric game metrics. It never returns ``host_user_id``, slot
occupant ids, narratives, faction decisions, or LLM prompts/responses.

Date handling: every writer stores UTC ISO-8601 text
(``datetime.now(timezone.utc).isoformat()``), so lexicographic comparison
and ``substr(created_at, 1, 10)`` day bucketing are chronological. Legacy
rows with an empty ``created_at`` are excluded from ranged queries.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import json
import logging
import os
import uuid
from typing import Any

logger = logging.getLogger("histrategy.operator")

TURN_DISTRIBUTION_BUCKETS: list[tuple[str, int, int | None]] = [
    ("0", 0, 0),
    ("1", 1, 1),
    ("2", 2, 2),
    ("3", 3, 3),
    ("4", 4, 4),
    ("5–9", 5, 9),
    ("10–19", 10, 19),
    ("20–29", 20, 29),
    ("30–49", 30, 49),
    ("50+", 50, None),
]

SURVIVAL_THRESHOLDS = [1, 2, 3, 5, 8, 10, 15, 20, 30, 40, 50]

# UserRole.ADMIN value in emergence-orchestrator/core/models.py.
ADMIN_ROLE = "admin"


# ---------------------------------------------------------------------------
# Authorization + audit
# ---------------------------------------------------------------------------


def require_admin(
    x_user_id: str = "",
    x_user_role: str = "",
    x_operator_token: str = "",
    client_host: str = "",
) -> str:
    """Return the acting admin id, or raise HTTP 403 (fail closed).

    ``client_host`` is the direct TCP peer (``request.client.host``). It is
    only consulted for the trusted-proxy channel; the token channel works
    from any peer because the secret itself is the credential. The audit
    actor is the user id on the proxy channel, or the literal
    ``"operator-token"`` on the token channel.
    """
    token = os.environ.get("HISTRATEGY_OPERATOR_TOKEN", "")
    if token and x_operator_token and hmac.compare_digest(x_operator_token, token):
        return x_user_id or "operator-token"

    if (
        x_user_id
        and (x_user_role or "").strip().lower() == ADMIN_ROLE
        and _proxy_user_id_trusted()
        and is_trusted_proxy_peer(client_host)
    ):
        return x_user_id

    _forbidden()


# Backwards-compatible alias: endpoints keep their historical "operator"
# naming, but the authorization requirement is the ADMIN role.
require_operator = require_admin


def _forbidden() -> None:
    from fastapi import HTTPException

    raise HTTPException(
        status_code=403,
        detail=(
            "Admin access required: this panel is limited to the ADMIN role "
            "(UserRole.ADMIN). Configure HISTRATEGY_OPERATOR_TOKEN for a "
            "server-side deployment, or HISTRATEGY_OPERATOR_TRUST_PROXY_USER_ID=1 "
            "behind the trusted orchestrator proxy which injects X-User-Role."
        ),
    )


def _proxy_user_id_trusted() -> bool:
    """Whether a proxy-injected X-User-Id may be honoured at all."""
    return os.environ.get("HISTRATEGY_OPERATOR_TRUST_PROXY_USER_ID", "") == "1"


def is_trusted_proxy_peer(client_host: str) -> bool:
    """True when the direct peer is loopback/private (same-host proxy).

    The orchestrator runs on the same host/network as this service, so a
    proxy-injected identity only ever arrives from a non-public peer. A
    request whose direct peer is a public address is a browser (or scanner)
    talking to us directly and forging headers -- never trusted.
    """
    import ipaddress

    host = (client_host or "").strip()
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # Unknown/non-IP peer labels are not trusted. Production socket peers
        # are IP addresses; tests that exercise this channel inject an
        # explicit loopback/private client address instead.
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_reserved


def audit(actor: str, action: str, room_ref: str = "") -> None:
    """Best-effort audit row; never fail the operator read because of it."""
    try:
        from histrategy.db.connection import execute_write

        execute_write(
            "INSERT INTO operator_audit_log (id, actor, action, room_ref, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                uuid.uuid4().hex,
                (actor or "")[:128],
                action[:64],
                (room_ref or "")[:64],
                _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
            ),
        )
    except Exception as exc:  # noqa: BLE001 -- audit must not break reads
        logger.warning("operator audit write failed: %s", exc)


def redact_room_ref(room_id: str) -> str:
    """Stable, non-reversible room reference safe to show in dashboards."""
    return hashlib.sha256(room_id.encode("utf-8")).hexdigest()[:12]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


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
    return float(sorted_values[low] + frac * (sorted_values[high] - sorted_values[low]))


def _round(value: float | None, digits: int = 1) -> float | None:
    return None if value is None else round(float(value), digits)


def _range_window(days: int) -> tuple[str, list[str]]:
    """Return (cutoff_iso, day_labels) for the last ``days`` UTC days inclusive."""
    days = max(1, min(365, int(days or 30)))
    today = _dt.datetime.now(_dt.timezone.utc).date()
    start = today - _dt.timedelta(days=days - 1)
    labels = [(start + _dt.timedelta(days=i)).isoformat() for i in range(days)]
    cutoff = f"{labels[0]}T00:00:00+00:00"
    return cutoff, labels


def _rows(sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    from histrategy.db.connection import execute

    return execute(sql, params)


# ---------------------------------------------------------------------------
# Overview aggregation
# ---------------------------------------------------------------------------


def build_overview(days: int = 30) -> dict[str, Any]:
    """Aggregate KPIs for the operator overview panel.

    Cohort semantics: room-based KPIs (turn distribution, survival) cover
    rooms *created* inside the window. ``active_rooms`` / ``total_turns``
    instead count activity that happened inside the window, including
    older rooms that were played recently.
    """
    cutoff, labels = _range_window(days)

    # --- daily series (zero-filled in Python) ---
    room_rows = _rows(
        "SELECT substr(created_at, 1, 10) AS day, COUNT(*) AS c FROM game_room "
        "WHERE created_at >= ? GROUP BY day",
        (cutoff,),
    )
    rooms_by_day = {str(r["day"]): int(r["c"]) for r in room_rows}
    turn_rows = _rows(
        "SELECT substr(created_at, 1, 10) AS day, COUNT(*) AS c FROM quarter_turn "
        "WHERE created_at >= ? GROUP BY day",
        (cutoff,),
    )
    turns_by_day = {str(r["day"]): int(r["c"]) for r in turn_rows}

    # --- room cohort: turn counts drive distribution + survival ---
    cohort = _rows(
        "SELECT quarter_number, is_public, scenario, host_user_id FROM game_room "
        "WHERE created_at >= ?",
        (cutoff,),
    )
    turn_counts = sorted(int(r.get("quarter_number") or 0) for r in cohort)
    rooms_created = len(cohort)
    public_rooms = sum(1 for r in cohort if int(r.get("is_public") or 0) == 1)
    distinct_hosts = len({str(r.get("host_user_id") or "") for r in cohort} - {""})

    distribution = []
    for label, lo, hi in TURN_DISTRIBUTION_BUCKETS:
        count = sum(1 for q in turn_counts if q >= lo and (hi is None or q <= hi))
        distribution.append({"label": label, "count": count})

    survival = {
        "thresholds": SURVIVAL_THRESHOLDS,
        "ratios": [
            round(sum(1 for q in turn_counts if q >= t) / rooms_created, 4) if rooms_created else 0.0
            for t in SURVIVAL_THRESHOLDS
        ],
    }

    # --- scenario mix ---
    scenario_map: dict[str, dict[str, Any]] = {}
    for r in cohort:
        name = str(r.get("scenario") or "unknown")
        entry = scenario_map.setdefault(name, {"scenario": name, "rooms": 0, "turns_total": 0})
        entry["rooms"] += 1
        entry["turns_total"] += int(r.get("quarter_number") or 0)
    scenarios = [
        {
            "scenario": e["scenario"],
            "rooms": e["rooms"],
            "avg_turns": _round(e["turns_total"] / e["rooms"]) if e["rooms"] else 0.0,
        }
        for e in sorted(scenario_map.values(), key=lambda x: x["rooms"], reverse=True)
    ]

    # --- activity inside the window (any cohort) ---
    active_row = _rows(
        "SELECT COUNT(DISTINCT room_id) AS c FROM quarter_turn WHERE created_at >= ?",
        (cutoff,),
    )
    active_rooms = int(active_row[0]["c"]) if active_row else 0
    total_turns = sum(turns_by_day.values())

    # --- UI events + faction mix (from event_tracks) ---
    event_rows = _rows(
        "SELECT event, COUNT(*) AS c FROM event_tracks WHERE created_at >= ? "
        "GROUP BY event ORDER BY c DESC",
        (cutoff,),
    )
    events = [{"event": str(r["event"]), "count": int(r["c"])} for r in event_rows]

    faction_rows = _rows(
        "SELECT faction_id, COUNT(DISTINCT room_id) AS c FROM event_tracks "
        "WHERE created_at >= ? AND faction_id IS NOT NULL AND faction_id <> '' "
        "GROUP BY faction_id ORDER BY c DESC LIMIT 20",
        (cutoff,),
    )
    factions = [
        {"faction": str(r["faction_id"]), "active_rooms": int(r["c"])} for r in faction_rows
    ]

    text_row = _rows(
        "SELECT AVG(text_len) AS a FROM event_tracks WHERE created_at >= ? AND text_len > 0",
        (cutoff,),
    )
    avg_text_len = _round(float(text_row[0]["a"]), 0) if text_row and text_row[0]["a"] is not None else None

    # --- server-side LLM latency / errors (llm_call_log) ---
    lat_rows = _rows(
        "SELECT latency_ms FROM llm_call_log WHERE created_at >= ? AND latency_ms > 0 "
        "AND status = 'completed'",
        (cutoff,),
    )
    latencies = sorted(int(r["latency_ms"]) for r in lat_rows)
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
            "call_type": str(r["call_type"]),
            "calls": int(r["c"]),
            "avg_latency_ms": _round(float(r["a"]), 0) if r["a"] is not None else None,
        }
        for r in type_rows
    ]

    return {
        "range_days": len(labels),
        "generated_at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
        "kpis": {
            "rooms_created": rooms_created,
            "active_rooms": active_rooms,
            "total_turns": total_turns,
            "distinct_hosts": distinct_hosts,
            "public_rooms": public_rooms,
            "public_ratio": round(public_rooms / rooms_created, 4) if rooms_created else 0.0,
            "avg_turns": _round(sum(turn_counts) / rooms_created, 1) if rooms_created else None,
            "p50_turns": _round(_percentile(turn_counts, 50)),
            "p75_turns": _round(_percentile(turn_counts, 75)),
            "p90_turns": _round(_percentile(turn_counts, 90)),
            "total_events": sum(e["count"] for e in events),
            "avg_text_len": avg_text_len,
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
        "turn_distribution": distribution,
        "survival": survival,
        "scenarios": scenarios,
        "factions": factions,
        "events": events,
        "llm": {"by_type": llm_by_type},
        "notes": [
            "Room KPIs cover rooms created inside the window; recent rooms are right-censored in the survival curve.",
            "Latency is server-side llm_call_log.latency_ms (completed calls only).",
            "Legacy rows with empty created_at are excluded from ranged queries.",
        ],
    }


# ---------------------------------------------------------------------------
# Single-room drill-down (redacted)
# ---------------------------------------------------------------------------


def _faction_stats_from_turn(state_changes_raw: Any, baseline_raw: Any) -> dict[str, dict[str, Any]]:
    """Extract per-faction numeric metrics from a settled turn, defensively."""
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
                        str(k): v
                        for k, v in values.items()
                        if isinstance(v, (int, float)) and not isinstance(v, bool)
                    }
            if cleaned:
                return cleaned
    return {}


def _captures_from_turn(baseline_raw: Any, state_changes_raw: Any) -> list[dict[str, str]]:
    for raw in (baseline_raw, state_changes_raw):
        if not raw:
            continue
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            continue
        if isinstance(data, dict):
            captures = data.get("captures")
            if isinstance(captures, list):
                out = []
                for c in captures:
                    if isinstance(c, dict):
                        out.append(
                            {
                                "territory": str(c.get("territory") or ""),
                                "attacker": str(c.get("attacker") or ""),
                                "defender": str(c.get("defender") or ""),
                            }
                        )
                return out
    return []


def build_room_detail(room_id: str) -> dict[str, Any] | None:
    """Redacted single-room view for operators; None when the room is unknown."""
    from histrategy.db.connection import execute_one

    room = execute_one(
        "SELECT id, scenario, phase, year, season, quarter_number, is_public, "
        "created_at, updated_at FROM game_room WHERE id = ?",
        (room_id,),
    )
    if not room:
        return None

    turns = _rows(
        "SELECT quarter_number, year, season, created_at, state_changes, baseline_result "
        "FROM quarter_turn WHERE room_id = ? ORDER BY quarter_number ASC",
        (room_id,),
    )

    turn_labels: list[str] = []
    metrics: dict[str, dict[str, list[Any]]] = {}
    captures: list[dict[str, Any]] = []
    for t in turns:
        q = int(t.get("quarter_number") or 0)
        turn_labels.append(f"Q{q}")
        stats = _faction_stats_from_turn(t.get("state_changes"), t.get("baseline_result"))
        for faction_id, values in stats.items():
            per_metric = metrics.setdefault(faction_id, {})
            for metric, value in values.items():
                series = per_metric.setdefault(metric, [None] * (len(turn_labels) - 1))
                series.append(value)
        # Keep every faction series aligned with turn_labels length.
        for per_metric in metrics.values():
            for series in per_metric.values():
                while len(series) < len(turn_labels):
                    series.append(None)
        turn_captures = _captures_from_turn(t.get("baseline_result"), t.get("state_changes"))
        if turn_captures:
            captures.append({"quarter": q, "captures": turn_captures})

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
        "captures": captures,
        "events": [{"event": str(r["event"]), "count": int(r["c"])} for r in event_rows],
    }

"""
Database models — thin ORM wrappers for histrategy's SQL tables.

All models use TEXT for UUIDs (SQLite/PostgreSQL compatible).
JSON fields are serialized/deserialized via json.dumps/loads.
"""

from __future__ import annotations

import contextlib
import uuid
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from .connection import _IS_SQLITE, execute, execute_one, execute_write, json_dumps, json_loads, transaction


def _engine_version() -> str:
    """当前**实际生效**的引擎标识，写入 game_room.engine_version。

    V1 下线后不再读 HISTRATEGY_ENGINE 原始值 —— 若环境变量留了 "v1"，
    记录下来的会是回退后的真实引擎（v3），而不是那个已失效的值。
    """
    try:
        from ..engine.engine_switch import detect_engine_mode

        return detect_engine_mode().value
    except Exception:
        return ""


if TYPE_CHECKING:
    from histrategy.engine.game_room import GameRoom


# ── GameRoom DB Model ────────────────────────────────────


_SETTLED_FACTIONS_CACHE: dict[str, list[str]] = {}


def settled_factions_for_scenario(scenario: str) -> list[str]:
    """每回合需要结算状态的势力 = 剧本的 `available ∪ major_npc`。

    2026-10-04（用户裁定）：罗马 4 个、三国 3 个。其余是"世界布景"。
    返回 [] 表示"全部结算"（向后兼容：剧本加载失败或 V1 旧剧本名）。
    """
    if not scenario:
        return []
    if scenario in _SETTLED_FACTIONS_CACHE:
        return _SETTLED_FACTIONS_CACHE[scenario]
    ids: list[str] = []
    try:
        from histrategy.engine.scenario_loader import ScenarioLoader

        ids = ScenarioLoader(scenario).settled_factions
    except Exception:
        ids = []
    _SETTLED_FACTIONS_CACHE[scenario] = ids
    return ids


def _serialize_world_state(ws) -> dict | None:
    """Serialize a WorldState to a JSON-safe dict for DB persistence.

    WorldState 是 dataclass，含 enum 字段（Season, TerrainType, UnitType,
    HistoricalMode），json.dumps 不能直接处理 —— WorldStateSnapshot 把它们递归转成 `.value`。

    IMPORTANT（不变式，勿改成调 to_dict）：旧的 WorldState.to_dict() 会丢掉
    territories / armies / characters（Bug H35l），所以我们**一律**用
    WorldStateSnapshot 保留全部字段。回归测试
    `test_serialization_never_calls_to_dict` 用"给 to_dict 装地雷"的方式锁死
    这条不变式 —— 一旦有人改回 to_dict，测试立刻炸。
    """
    if ws is None:
        return None
    from histrategy_engine.world import WorldStateSnapshot

    result = WorldStateSnapshot.from_world_state(ws).to_dict()
    # H18d: 诊断日志 — 序列化时 territories 的 owner_id 状态。
    # 用于查清「owner_id 反序列化后经常为空」是序列化时丢（territories 已被
    # H35k 清空 / H35l 历史遗留）还是反序列化时丢（字段名不匹配）。
    import logging as _logging

    _log = _logging.getLogger("histrategy.db")
    try:
        _terrs = result.get("territories") or {}
        if not _terrs:
            _log.warning(
                "[owner_id-diag] _serialize: ws.territories is EMPTY — "
                "owner_id will be lost on round-trip (H35k/H35l suspected)"
            )
        else:
            _empty = sum(1 for _td in _terrs.values() if isinstance(_td, dict) and not _td.get("owner_id"))
            if _empty:
                _log.warning(
                    "[owner_id-diag] _serialize: %d/%d territories have empty owner_id",
                    _empty,
                    len(_terrs),
                )
    except Exception:
        pass
    return result


def _json_safe_deep_convert(obj):
    """Recursively convert Enum keys/values to strings for JSON serialization.

    Handles dataclass objects, dicts with Enum keys (e.g. UnitType in army
    units), lists, tuples, and individual Enum values.
    """
    from dataclasses import asdict, is_dataclass
    from enum import Enum

    if isinstance(obj, Enum):
        return obj.value
    if is_dataclass(obj):
        return {k: _json_safe_deep_convert(v) for k, v in asdict(obj).items()}
    if isinstance(obj, dict):
        # H37d-fix: Enum dict keys (e.g. UnitType in army.units) must serialize as
        # their .value ("cavalry"), NOT str() ("UnitType.CAVALRY"). The reload path
        # does `UnitType(key)` which only accepts the .value form — str() produced
        # "UnitType.CAVALRY", which failed and corrupted unit keys to None
        # (→ KeyError: None in _army_speed). Use the recursive converter for keys.
        return {_json_safe_deep_convert(k): _json_safe_deep_convert(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe_deep_convert(v) for v in obj]
    return obj


def save_room(room: GameRoom, world_state_dict: dict | None = None):
    """INSERT or UPDATE a GameRoom in the database.

    Args:
        room: GameRoom to save
        world_state_dict: WorldState serialized to dict. If None, it is
            auto-extracted from ``room.world_state`` (handles both local and
            engine WorldState flavors) — so a bare ``save_room(room)`` can
            never accidentally NULL out the persisted world state.
    """
    if world_state_dict is None and room.world_state is not None:
        world_state_dict = _serialize_world_state(room.world_state)

    existing = execute_one("SELECT id FROM game_room WHERE id = ?", (room.id,))

    slots_json = json_dumps({fid: s.to_dict() for fid, s in room.slots.items()})
    summaries_json = json_dumps(room.turn_summaries)
    metadata_json = json_dumps(getattr(room, "metadata", {}))
    ws_json = json_dumps(world_state_dict) if world_state_dict else None
    now = datetime.now(timezone.utc).isoformat()

    if existing:
        execute_write(
            """UPDATE game_room SET
                year = ?, season = ?, quarter_number = ?, phase = ?,
                world_state = ?, slots = ?, turn_summaries = ?, metadata = ?,
                is_public = ?, engine_version = ?, updated_at = ?
            WHERE id = ? AND quarter_number <= ?""",
            (
                room.year,
                room.season,
                room.quarter_number,
                room.phase.value,
                ws_json,
                slots_json,
                summaries_json,
                metadata_json,
                1 if room.is_public else 0,
                _engine_version(),
                now,
                room.id,
                room.quarter_number,
            ),
        )
    else:
        execute_write(
            """INSERT INTO game_room
                (id, scenario, year, season, quarter_number,
                 phase, world_state, slots, decision_timeout,
                 turn_summaries, engine_version, created_at, updated_at, host_user_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                room.id,
                room.scenario,
                room.year,
                room.season,
                room.quarter_number,
                room.phase.value,
                ws_json,
                slots_json,
                room.decision_timeout,
                summaries_json,
                _engine_version(),
                now,
                now,
                getattr(room, "host_user_id", ""),
            ),
        )
        # If metadata column exists, set it
        with contextlib.suppress(Exception):
            execute_write(
                "UPDATE game_room SET metadata = ? WHERE id = ?",
                (metadata_json, room.id),
            )


def deserialize_world_state(ws_data: dict) -> WorldState:
    """Rebuild a full engine WorldState from a DB-persisted dict.

    NOTE: engine WS.from_dict() only restores factions + basic fields —
    it DROPS territories/armies/characters. We rebuild them manually so
    Rome V3 rooms keep their land/armies across reloads (else resolve
    degrades to empty world state).

    Raises ValueError on missing/corrupt data instead of silently falling
    back to Three Kingdoms defaults (207 AD is wrong for e.g.
    rome-triumvirate).
    """
    from histrategy_engine.world import (
        Army,
        Character,
        FactionState,
        Season,
        StrategicPoint,
        Territory,
        WorldStateSnapshot,
    )
    from histrategy_engine.world import (
        WorldState as WS,
    )


    ws_data = WorldStateSnapshot.from_dict(ws_data).data

    # Map season string → season_index (snapshot uses "spring", WorldState expects int)
    _SEASON_MAP = {"spring": 0, "summer": 1, "autumn": 2, "winter": 3}
    _SEASON_NAMES = ["spring", "summer", "autumn", "winter"]
    if "season" in ws_data and "season_index" not in ws_data:
        season_str = ws_data["season"]
        if season_str not in _SEASON_MAP:
            raise ValueError(f"invalid season in world_state: {season_str!r}")
        ws_data["season_index"] = _SEASON_MAP[season_str]
    elif "season_index" not in ws_data and "season" not in ws_data:
        raise ValueError("world_state missing required field 'season'")

    ws = WS()
    if "year" not in ws_data:
        raise ValueError("world_state missing required field 'year' (refusing to fall back to 207)")
    ws.year = ws_data["year"]
    ws.turn_number = ws_data.get("turn_number", ws_data.get("turn", 1))
    si = ws_data.get("season_index", 0)
    try:
        ws.season = Season(_SEASON_NAMES[si % 4])
    except Exception:
        try:
            ws.season = Season(ws_data.get("season", "spring"))
        except Exception:
            raise ValueError(f"invalid season in world_state: {ws_data.get('season')!r}")
    if "scenario" not in ws_data:
        raise ValueError("world_state missing required field 'scenario'")
    ws.scenario = ws_data["scenario"]
    ws.resource_units = dict(ws_data.get("resource_units", {}))
    ws.player_faction_id = ws_data.get("player_faction_id", "")
    ws.player_deviation = ws_data.get("player_deviation", 0.0)
    ws.pending_regional_submissions = dict(ws_data.get("pending_regional_submissions", {}) or {})
    ws.completed_events = list(ws_data.get("completed_events", []) or [])
    ws.event_history = list(ws_data.get("event_history", ws_data.get("event_log", [])) or [])

    # ── 结算范围：**必须在这里重新推导**（2026-10-04）──
    # `is_settled()` 看的就是 `ws.settled_faction_ids`，而空列表的含义是
    # "全部结算"。此前这个字段从不在这里恢复 —— 于是「只有 N 个势力参与结算」
    # 这条规则**每经历一次 DB 往返就静默失效**：进程内（房间刚创建）生效，
    # 一旦 `load_room()` 从 DB 反序列化就退回全体结算。
    # 生产实测：修复后新建的房间，sextus_pompey 依然被写 game_state / turn_delta。
    # 现在不从 blob 里读，而是**每次按 scenario 推导** —— 这样 scenario.toml
    # 一改就生效，也不会被历史的脏 blob 带偏。
    ws.settled_faction_ids = settled_factions_for_scenario(ws.scenario or "")

    # Rebuild factions
    for fid, fd in (ws_data.get("factions") or {}).items():
        try:
            # NOTE: _worldstate_to_dict() does NOT serialize `id`, so the naive
            # FactionState(**fd) reconstruction raises TypeError (missing required
            # `id`) and fell through to the except branch — which reset EVERYTHING
            # to dataclass defaults (strength_actual=5000, population=0, food=3000,
            # treasury=5000, morale=50). That single fallback was the root cause of
            # both the "troops stuck at 5000" and "population collapse to 1" bugs.
            # Pass id=fid explicitly so the full state round-trips.
            ws.factions[fid] = FactionState(
                id=fid,
                **{k: v for k, v in fd.items() if k in FactionState.__dataclass_fields__ and k != "id"},
            )
        except Exception:
            ws.factions[fid] = FactionState(id=fid, name=fd.get("name", fid), ruler_id=fd.get("ruler_id", fid))

    # Rebuild territories (with enum terrain_type)

    from histrategy_engine.world import TerrainType

    def _enum(cls, val):
        if val is None:
            return None
        if isinstance(val, cls):
            return val
        try:
            return cls(val)
        except Exception:
            return None

    for tid, td in (ws_data.get("territories") or {}).items():
        try:
            td2 = dict(td)
            td2["terrain_type"] = _enum(TerrainType, td.get("terrain_type"))
            sps = td.get("strategic_points") or []
            td2["strategic_points"] = [StrategicPoint(**sp) if isinstance(sp, dict) else sp for sp in sps]
            ws.territories[tid] = Territory(**{k: v for k, v in td2.items() if k in Territory.__dataclass_fields__})
        except Exception:
            pass  # skip corrupt territory

    # Rebuild characters
    for cid, cd in (ws_data.get("characters") or {}).items():
        try:
            ws.characters[cid] = Character(**{k: v for k, v in cd.items() if k in Character.__dataclass_fields__})
        except Exception:
            pass

    # Rebuild armies (units dict keyed by UnitType enum)
    from histrategy_engine.world import UnitType

    for aid, ad in (ws_data.get("armies") or {}).items():
        try:
            ad2 = dict(ad)
            units = ad.get("units") or {}
            ad2["units"] = {_enum(UnitType, k): v for k, v in units.items()}
            ws.armies[aid] = Army(**{k: v for k, v in ad2.items() if k in Army.__dataclass_fields__})
        except Exception:
            pass

    # Territory ownership is authoritative; faction.territories is only a cache.
    from histrategy_engine.world import sync_faction_territories

    sync_faction_territories(ws)

    # H18d: 诊断日志 — 反序列化后 territories 的 owner_id 状态
    import logging as _logging

    _log = _logging.getLogger("histrategy.db")
    try:
        _terrs = getattr(ws, "territories", {}) or {}
        if _terrs:
            _empty = sum(1 for _t in _terrs.values() if not (getattr(_t, "owner_id", "") or ""))
            if _empty:
                _log.warning(
                    "[owner_id-diag] _deserialize: %d/%d territories have empty owner_id after rebuild",
                    _empty,
                    len(_terrs),
                )
    except Exception:
        pass

    return ws


def _backfill_current_quarter_snapshots(room) -> None:
    """Upgrade rooms saved before complete current-quarter snapshots were required."""
    ws = getattr(room, "world_state", None)
    if ws is None or room.quarter_number <= 0:
        return
    try:
        from histrategy_engine.world import is_settled

        required = {fid for fid in ws.factions if is_settled(ws, fid)}
    except ImportError:
        required = set(ws.factions)
    required.update(
        (getattr(territory, "owner_id", "") or "")
        for territory in ws.territories.values()
        if (getattr(territory, "owner_id", "") or "") in ws.factions
    )
    existing = {row.get("faction_id") for row in get_latest_game_states(room.id, room.quarter_number)}
    for fid in sorted(required - existing):
        faction = ws.factions[fid]
        territories = [
            {"id": tid, "name": getattr(territory, "name", tid), "population": getattr(territory, "population", 0)}
            for tid, territory in ws.territories.items()
            if (getattr(territory, "owner_id", "") or "") == fid
        ]
        save_game_state(
            room.id,
            room.quarter_number,
            fid,
            population=int(getattr(faction, "population", 0) or 0),
            troops=int(getattr(faction, "strength_actual", 0) or 0),
            food=getattr(faction, "food", 0),
            treasury=getattr(faction, "treasury", 0),
            morale=int(getattr(faction, "morale_actual", 50) or 0),
            territories=territories,
            policies=getattr(faction, "policies", {}) or {},
            is_active=bool(getattr(faction, "is_active", True)),
        )


def load_room(room_id: str) -> GameRoom | None:
    """Load a GameRoom from the database, including world_state.

    Returns None if room not found.
    """
    from histrategy.engine.faction_slot import FactionSlot
    from histrategy.engine.game_room import GameRoom, RoomPhase

    row = execute_one("SELECT * FROM game_room WHERE id = ?", (room_id,))
    if not row:
        return None

    slots_data = json_loads(row.get("slots", "{}")) or {}
    slots = {}
    for fid, sd in slots_data.items():
        slots[fid] = FactionSlot.from_dict(sd)

    turn_summaries = json_loads(row.get("turn_summaries", "[]")) or []

    room = GameRoom(
        id=row["id"],
        scenario=row.get("scenario", "three-kingdoms"),
        year=row.get("year", 207),
        season=row.get("season", "春"),
        quarter_number=row.get("quarter_number", 0),
        phase=RoomPhase(row.get("phase", "lobby")),
        decision_timeout=row.get("decision_timeout", 300),
        turn_summaries=turn_summaries,
        is_public=bool(row.get("is_public", 0)),
        host_user_id=row.get("host_user_id", ""),
    )
    room.slots = slots

    # Restore major_npc_ids from slots (any AI_NPC type = major NPC)
    # This survives DB roundtrip without needing a schema migration
    room.major_npc_ids = {fid for fid, s in slots.items() if s.occupant_type.value == "ai_npc" and s.is_active}

    # Restore metadata (lang, etc.) — survives server restart
    metadata_raw = row.get("metadata")
    if metadata_raw:
        try:
            room.metadata = json_loads(metadata_raw) or {}
        except Exception:
            room.metadata = {}

    # Restore world_state from DB (survives server restart)
    ws_data = json_loads(row.get("world_state"))
    if ws_data:
        # NOTE: propagate deserialize errors — a missing/corrupt world_state
        # must NOT silently degrade to Three Kingdoms defaults (207 AD is
        # wrong for e.g. rome-triumvirate). Callers can decide how to handle.
        room.world_state = deserialize_world_state(ws_data)

    # Existing rooms may predate complete snapshots. Backfill only missing rows
    # from the DB-restored world; never overwrite an existing authoritative row.
    _backfill_current_quarter_snapshots(room)
    return room


def load_world_state_dict(room_id: str) -> dict | None:
    """Load just the world_state JSON from a room (without rebuilding GameRoom)."""
    row = execute_one("SELECT world_state FROM game_room WHERE id = ?", (room_id,))
    if not row:
        return None
    return json_loads(row.get("world_state"))


# ── Quarter Turn DB ──────────────────────────────────────


def save_quarter_turn(
    room_id: str,
    quarter_number: int,
    year: int,
    season: str,
    faction_decisions: dict,
    baseline_result: dict | None = None,
    macro_delta: dict | None = None,
    narratives: dict | None = None,
    state_changes: dict | None = None,
    token_usage: dict | None = None,
) -> str:
    """Save a quarter_turn record. Returns the new record ID."""
    turn_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()

    execute_write(
        """INSERT INTO quarter_turn
            (id, room_id, quarter_number, year, season,
             faction_decisions, baseline_result, macro_delta,
             narratives, state_changes, token_usage, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            turn_id,
            room_id,
            quarter_number,
            year,
            season,
            json_dumps(faction_decisions),
            json_dumps(baseline_result) if baseline_result else None,
            json_dumps(macro_delta) if macro_delta else None,
            json_dumps(narratives) if narratives else None,
            json_dumps(state_changes) if state_changes else None,
            json_dumps(token_usage) if token_usage else None,
            now,
        ),
    )
    return turn_id


def start_advisor_request(room_id: str, faction_id: str, quarter_number: int, mode: str, lang: str, goal: str) -> str:
    """Save the API input before calling the advisor."""
    request_id = str(uuid.uuid4())
    execute_write(
        """INSERT INTO advisor_request (id, room_id, faction_id, quarter_number, mode, lang, goal, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (request_id, room_id, faction_id, quarter_number, mode, lang, goal, datetime.now(timezone.utc).isoformat()),
    )
    return request_id


def finish_advisor_request(
    request_id: str, status: str, *, analysis: str | None = None, plans: list[dict] | None = None,
) -> bool:
    """Update a request once, including its final validated output when available."""
    return bool(execute_write(
        """UPDATE advisor_request SET status = ?, analysis_markdown = ?, plans = ?
           WHERE id = ? AND status = 'started'""",
        (status, analysis, json_dumps(plans) if plans is not None else None, request_id),
    ))


def get_quarter_token_usage(room_id: str, quarter_number: int) -> dict | None:
    """Aggregate audited model usage, including deferred calls that have finished."""
    usage = execute_one(
        """SELECT SUM(total_tokens) AS total, SUM(prompt_tokens) AS prompt,
                  SUM(completion_tokens) AS completion, COUNT(*) AS llm_calls
           FROM llm_call_log WHERE room_id = ? AND quarter_number = ?""",
        (room_id, quarter_number),
    )
    return dict(usage) if usage and usage["total"] else None


def update_quarter_turn_narratives(room_id: str, quarter_number: int, narratives: dict) -> None:
    """Replace the provisional chronicle and refresh its model usage after streaming."""
    usage = get_quarter_token_usage(room_id, quarter_number)
    token_usage = json_dumps(usage) if usage else None
    execute_write(
        """UPDATE quarter_turn SET narratives = ?, token_usage = COALESCE(?, token_usage)
           WHERE room_id = ? AND quarter_number = ?""",
        (json_dumps(narratives) if narratives else None, token_usage, room_id, quarter_number),
    )


def get_quarter_turns(room_id: str, limit: int = 10) -> list[dict]:
    """Get recent quarter turns for a room."""
    return execute(
        """SELECT * FROM quarter_turn
        WHERE room_id = ?
        ORDER BY quarter_number DESC
        LIMIT ?""",
        (room_id, limit),
    )


# ── LLM Call Log ─────────────────────────────────────────


def log_llm_call(
    room_id: str,
    quarter_number: int,
    call_type: str,
    provider: str,
    model: str,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    reasoning_tokens: int | None = None,
    cached_tokens: int = 0,
    latency_ms: int = 0,
    system_prompt_type: str | None = None,
    user_prompt: str | None = None,
    response: str | None = None,
    error: str | None = None,
    faction_id: str | None = None,
    status: str = "completed",
    log_id: str | None = None,
) -> str:
    """Log an LLM call. Returns the log ID."""
    log_id = log_id or str(uuid.uuid4())

    execute_write(
        """INSERT INTO llm_call_log
            (id, room_id, quarter_number, call_type, faction_id,
             provider, model, prompt_tokens, completion_tokens,
             total_tokens, reasoning_tokens, cached_tokens, latency_ms,
             system_prompt_type, user_prompt, response, error, created_at, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (id) DO UPDATE SET
            prompt_tokens=excluded.prompt_tokens, completion_tokens=excluded.completion_tokens,
            total_tokens=excluded.total_tokens, reasoning_tokens=excluded.reasoning_tokens,
            cached_tokens=excluded.cached_tokens, latency_ms=excluded.latency_ms,
            response=excluded.response, error=excluded.error, status=excluded.status""",
        (
            log_id,
            room_id,
            quarter_number,
            call_type,
            faction_id,
            provider,
            model,
            prompt_tokens,
            completion_tokens,
            total_tokens,
            reasoning_tokens,
            cached_tokens,
            latency_ms,
            system_prompt_type,
            user_prompt,
            response,
            error,
            datetime.utcnow().isoformat(),
            status,
        ),
    )
    return log_id


# ── Game State (world state snapshot) ────────────────────


def save_game_state(
    room_id: str,
    quarter_number: int,
    faction_id: str,
    population: int = 0,
    troops: int = 0,
    food: float = 0,
    treasury: float = 0,
    morale: int = 50,
    territories: list | None = None,
    policies: dict | None = None,
    is_active: bool = True,
) -> str:
    """Save a faction's game state snapshot for a quarter.

    Returns the state ID.
    """
    state_id = str(uuid.uuid4())

    # Cross-DB upsert: SQLite uses INSERT OR REPLACE, PostgreSQL uses ON CONFLICT
    if _IS_SQLITE:
        execute_write(
            """INSERT OR REPLACE INTO game_state
                (id, room_id, quarter_number, faction_id,
                 population, troops, food, treasury, morale,
                 territories, policies, is_active)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                state_id,
                room_id,
                quarter_number,
                faction_id,
                population,
                troops,
                food,
                treasury,
                morale,
                json_dumps(territories) if territories else "[]",
                json_dumps(policies) if policies else "{}",
                1 if is_active else 0,
            ),
        )
    else:
        execute_write(
            """INSERT INTO game_state
                (id, room_id, quarter_number, faction_id,
                 population, troops, food, treasury, morale,
                 territories, policies, is_active, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (room_id, quarter_number, faction_id) DO UPDATE SET
                population = EXCLUDED.population,
                troops = EXCLUDED.troops,
                food = EXCLUDED.food,
                treasury = EXCLUDED.treasury,
                morale = EXCLUDED.morale,
                territories = EXCLUDED.territories,
                policies = EXCLUDED.policies,
                is_active = EXCLUDED.is_active""",
            (
                state_id,
                room_id,
                quarter_number,
                faction_id,
                population,
                troops,
                food,
                treasury,
                morale,
                json_dumps(territories) if territories else "[]",
                json_dumps(policies) if policies else "{}",
                1 if is_active else 0,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
    return state_id


def get_game_state(room_id: str, quarter_number: int, faction_id: str) -> dict | None:
    """Get a faction's game state for a specific quarter."""
    row = execute_one(
        """SELECT * FROM game_state
        WHERE room_id = ? AND quarter_number = ? AND faction_id = ?""",
        (room_id, quarter_number, faction_id),
    )
    if not row:
        return None
    return {
        "id": row["id"],
        "room_id": row["room_id"],
        "quarter_number": row["quarter_number"],
        "faction_id": row["faction_id"],
        "population": row["population"],
        "troops": row["troops"],
        "food": row["food"],
        "treasury": row["treasury"],
        "morale": row["morale"],
        "territories": json_loads(row.get("territories", "[]")),
        "policies": json_loads(row.get("policies", "{}")),
        "is_active": bool(row.get("is_active", 1)),
    }


def get_latest_game_states(room_id: str, quarter_number: int) -> list[dict]:
    """Get all factions' latest game states for a quarter.

    Deduplicates by (room_id, quarter_number, faction_id) using the most
    recent created_at row when duplicates exist (defense against race
    conditions or multi-path saves producing stale records).
    """
    from histrategy.db.connection import _IS_SQLITE as _IS_SQLITE

    if _IS_SQLITE:
        # SQLite: use subquery (no DISTINCT ON support)
        return execute(
            """SELECT gs.* FROM game_state gs
            INNER JOIN (
                SELECT faction_id, MAX(created_at) as max_created
                FROM game_state
                WHERE room_id = ? AND quarter_number = ?
                GROUP BY faction_id
            ) latest ON gs.faction_id = latest.faction_id AND gs.created_at = latest.max_created
            WHERE gs.room_id = ? AND gs.quarter_number = ?""",
            (room_id, quarter_number, room_id, quarter_number),
        )
    else:
        # PostgreSQL: use DISTINCT ON
        return execute(
            """SELECT DISTINCT ON (faction_id) *
            FROM game_state
            WHERE room_id = ? AND quarter_number = ?
            ORDER BY faction_id, created_at DESC""",
            (room_id, quarter_number),
        )


# ── Turn Delta (per-turn incremental changes) ──────────


def save_turn_delta(
    room_id: str,
    quarter_number: int,
    faction_id: str,
    delta_type: str,
    old_value: float,
    new_value: float,
    reason: str = "",
    source: str = "deterministic",
) -> str:
    """Save a per-turn delta record. Returns the delta ID."""
    delta_id = str(uuid.uuid4())
    delta = new_value - old_value
    now = datetime.now(timezone.utc).isoformat()

    execute_write(
        """INSERT INTO turn_delta
            (id, room_id, quarter_number, faction_id, delta_type,
             old_value, new_value, delta, reason, source, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            delta_id,
            room_id,
            quarter_number,
            faction_id,
            delta_type,
            old_value,
            new_value,
            delta,
            reason,
            source,
            now,
        ),
    )
    return delta_id


def get_turn_deltas(room_id: str, quarter_number: int) -> list[dict]:
    """Get all deltas for a quarter."""
    return execute(
        """SELECT * FROM turn_delta
        WHERE room_id = ? AND quarter_number = ?
        ORDER BY faction_id, delta_type""",
        (room_id, quarter_number),
    )


# ── Policy State (policies / tech tree) ─────────────────


def save_policy_state(
    room_id: str,
    quarter_number: int,
    faction_id: str,
    policy_type: str,
    policy_name: str,
    policy_level: int = 1,
    params: dict | None = None,
    status: str = "active",
) -> str:
    """Project catalog state atomically; history remains in quarterly snapshots."""
    with transaction():
        if policy_type == "catalog":
            execute_write(
                "DELETE FROM policy_state WHERE room_id=? AND faction_id=? AND policy_name=?",
                (room_id, faction_id, policy_name),
            )
        return _save_policy_state(
            room_id, quarter_number, faction_id, policy_type, policy_name, policy_level, params, status,
        )


def _save_policy_state(
    room_id: str,
    quarter_number: int,
    faction_id: str,
    policy_type: str,
    policy_name: str,
    policy_level: int = 1,
    params: dict | None = None,
    status: str = "active",
) -> str:
    """Save a policy/tech state. Returns the policy ID.

    Sets activated_at to now when status='active'. Revoked policies
    should use revoke_policy() which sets revoked_at.
    """
    policy_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()

    # Serialize params safely: if already a string, use as-is;
    # if a dict, json_dumps once; otherwise default to "{}"
    if params is None:
        params_json = "{}"
    elif isinstance(params, str):
        # Already serialized — use directly to avoid double-escaping
        params_json = params
    elif isinstance(params, dict):
        params_json = json_dumps(params)
    else:
        params_json = json_dumps(params)

    activated = now if status == "active" else ""

    if _IS_SQLITE:
        execute_write(
            """INSERT OR REPLACE INTO policy_state
                (id, room_id, quarter_number, faction_id, policy_type,
                 policy_name, policy_level, params, status, activated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                policy_id,
                room_id,
                quarter_number,
                faction_id,
                policy_type,
                policy_name,
                policy_level,
                params_json,
                status,
                activated,
            ),
        )
    else:
        execute_write(
            """INSERT INTO policy_state
                (id, room_id, quarter_number, faction_id, policy_type,
                 policy_name, policy_level, params, status, activated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (room_id, faction_id, policy_name, status) DO UPDATE SET
                quarter_number = EXCLUDED.quarter_number,
                policy_type = EXCLUDED.policy_type,
                policy_level = EXCLUDED.policy_level,
                params = EXCLUDED.params,
                activated_at = EXCLUDED.activated_at""",
            (
                policy_id,
                room_id,
                quarter_number,
                faction_id,
                policy_type,
                policy_name,
                policy_level,
                params_json,
                status,
                activated,
            ),
        )
    return policy_id


def get_active_policies(room_id: str, faction_id: str) -> list[dict]:
    """Get all active policies for a faction."""
    return execute(
        """SELECT * FROM policy_state
        WHERE room_id = ? AND faction_id = ? AND status = 'active'
        ORDER BY quarter_number""",
        (room_id, faction_id),
    )


def get_policies_by_quarter(room_id: str, quarter_number: int) -> list[dict]:
    """Get all policies for all factions at a specific quarter."""
    return execute(
        """SELECT * FROM policy_state
        WHERE room_id = ? AND quarter_number = ?
        ORDER BY faction_id, policy_name""",
        (room_id, quarter_number),
    )


def revoke_policy(room_id: str, faction_id: str, policy_name: str) -> bool:
    """Revoke a policy. Returns True if any row was updated."""
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).isoformat()
    result = execute_write(
        """UPDATE policy_state
        SET status = 'revoked', revoked_at = ?
        WHERE room_id = ? AND faction_id = ? AND policy_name = ? AND status = 'active'""",
        (now, room_id, faction_id, policy_name),
    )
    return result > 0


def advance_policies(room_id: str, current_quarter: int) -> int:
    """Auto-expire policies that have exceeded their duration.

    Policies without an explicit duration last 4 turns (quarters) by default.
    Looks at active policies' quarter_number (activated quarter) and expires
    any that are more than DEFAULT_POLICY_DURATION quarters old.

    Returns the number of policies expired.
    """
    from datetime import datetime, timezone

    DEFAULT_POLICY_DURATION = 4  # quarters

    active_policies = execute(
        """SELECT id, faction_id, policy_name, quarter_number
        FROM policy_state
        WHERE room_id = ? AND status = 'active'""",
        (room_id,),
    )

    now = datetime.now(timezone.utc).isoformat()
    expired_count = 0

    from histrategy_engine.policies import POLICY_CATALOG

    for p in active_policies:
        # Catalog expiry is settled by the engine using its persisted activation turn.
        if p["policy_name"] in POLICY_CATALOG:
            continue
        activated_q = p.get("quarter_number", 0)
        age = current_quarter - activated_q
        if age > DEFAULT_POLICY_DURATION:
            execute_write(
                """UPDATE policy_state
                SET status = 'expired', revoked_at = ?
                WHERE id = ? AND status = 'active'""",
                (now, p["id"]),
            )
            expired_count += 1

    return expired_count

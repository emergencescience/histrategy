"""
三國志略 — REST API Server

Thin FastAPI wrapper around the SQL-backed room system.
Provides HTTP endpoints for the Web client, orchestrator proxy, and external integrations.

API groups:
  /api/rooms/*        — Multiplayer rooms (PostgreSQL, symmetric)
  /api/single-player/* — Single-player thin wrapper over rooms
  /api/scenarios/*    — Scenario metadata + timeline
  /api/health         — Health check (LLM, engine, DB)

Usage:
    histrategy serve                 # Start server on :8080
    histrategy serve --port 3000     # Custom port
    histrategy serve --host 0.0.0.0  # Listen on all interfaces
"""

from __future__ import annotations

import datetime as _dt
import json as _json
import logging as _std_logging
import time as _time
import uuid
from typing import Any

_log = _std_logging.getLogger("histrategy.sse")

# ── SSE lifecycle counters (per process) ────────────────────────────────────
# The chronicle stream is the only place where a mobile client can lose a turn
# it already paid for. Until now nothing recorded whether a stream finished, so
# "SSE drops on phones" could not be measured — only guessed. These counters are
# exposed on /api/health and every transition is logged with an [sse] prefix so
# `railway logs` can slice them by device.
_SSE_STATS: dict[str, int] = {
    "started": 0,
    "completed": 0,
    "client_aborted": 0,  # generator closed before [DONE] → socket died / tab closed
    "errored": 0,  # narrative generation raised
    "client_reported": 0,  # client told us itself (beacon)
    "heartbeats": 0,
    "chunks": 0,
    "bytes": 0,
}
_SSE_HEARTBEAT_S = 10.0


def _sse_device(room) -> str:
    """Device class recorded on the room at creation (mobile/desktop/tablet)."""
    meta = getattr(room, "metadata", None)
    if isinstance(meta, dict):
        return str(meta.get("device_type") or "unknown")
    return "unknown"


# ─── Shared Helpers ──────────────────────────────────────────────


# ── advisor 灰度（设计文档 §2/§6）─────────────────────────────────────────
# 默认：只对白名单剧本开启。环境变量可覆盖，好处是**不用重新部署前端**就能关：
#   HISTRATEGY_ADVISOR_FIRST=0  → 全局关闭（回滚到现状）
#   HISTRATEGY_ADVISOR_FIRST=1  → 全局开启（本地联调/全量）
# 未设置             → 只对 ADVISOR_FIRST_SCENARIOS 里的剧本开启
#
# ⚠️ 这个开关只决定「要不要向模型索要第 4 块：玩家决策解析（Your Plan）」——
#    它**不**决定前端是否隐藏「发送」按钮（那是前端 ADVISOR_FIRST_SCENARIOS 的事）。
#    three-kingdoms 2026-10-12 起进入 3 周灰度（至 2026-11-02）：前端**保留**
#    「发送」按钮，这里开放第 4 块，让自由文本也能先看到结构化解析预览 +
#    提交后回显 chips —— 目标是消灭 ~11% 的「0 命令回合」沉默失败。
#    实验记录：emergence-meta/internal/design/2026-10-12-three-kingdoms-advisor-gray.md
ADVISOR_FIRST_SCENARIOS = {"rome-triumvirate", "three-kingdoms"}


def _advisor_first_enabled(scenario: str) -> bool:
    """本轮是否走 advisor-first（决定要不要向模型索要第 4 块「玩家决策解析」）。

    关闭时**不索要第 4 块** —— 这既是回滚开关，也是一根省 token 的杠杆。
    """
    import os

    raw = (os.environ.get("HISTRATEGY_ADVISOR_FIRST") or "").strip().lower()
    if raw in ("0", "false", "off", "no"):
        return False
    if raw in ("1", "true", "on", "yes"):
        return True
    return (scenario or "").strip() in ADVISOR_FIRST_SCENARIOS


def _resolve_advisor_lang(query_lang: str, room) -> str:
    """决定军师用哪种语言说话。

    优先级：**页面传来的 lang > 房间 metadata.lang > "zh"**。

    为什么需要页面优先：房间创建时写入的 metadata.lang 可能缺失或与当前页面不一致，
    旧实现只认它、且端点未接收 lang 参数（前端的 &lang=en 被 FastAPI 忽略），
    结果就是"英文页面上的军师说中文"。
    """
    q = (query_lang or "").strip().lower()
    if q:
        return q
    meta = getattr(room, "metadata", None) or {}
    try:
        return str(meta.get("lang") or "zh")
    except AttributeError:
        return "zh"


def _sse_error(message: str):
    """Yield an SSE error event."""
    import json

    yield f"data: {json.dumps({'error': message})}\n\n"
    yield "data: [DONE]\n\n"


def _safe_json_loads(value: str | None, default: Any = None) -> Any:
    """Safely deserialize a JSON string, returning default on failure."""
    if not value:
        return default
    try:
        import json as _json

        return _json.loads(value)
    except (TypeError, ValueError):
        return default


def _faction_is_border(ws: Any, faction_id: str, other_id: str) -> bool:
    """基于 territory.neighbors 判断 other 势力是否与 faction 接壤。

    两个势力接壤 ⟺ 存在一对 (我方城池, 对方城池) 直接相邻。
    """
    faction = ws.factions.get(faction_id)
    other = ws.factions.get(other_id)
    if not faction or not other:
        return False
    my_terrs = set(getattr(faction, "territories", []) or [])
    other_terrs = set(getattr(other, "territories", []) or [])
    territories = getattr(ws, "territories", {}) or {}
    for tid in my_terrs:
        t = territories.get(tid)
        if not t:
            continue
        for nid in getattr(t, "neighbors", []) or []:
            if nid in other_terrs:
                return True
    return False


# ─── FastAPI App ─────────────────────────────────────────────────

_llm_provider: str | None = None  # Set by run_server / create_app


def create_app(llm_provider: str | None = None) -> Any:
    """Create and configure the FastAPI application."""
    global _llm_provider

    # Auto-detect LLM provider from environment if not explicitly set
    if llm_provider:
        _llm_provider = llm_provider
    elif not _llm_provider:
        from histrategy.llm.adapter import detect_provider as _detect_provider

        _detected = _detect_provider()
        _llm_provider = _detected.get("name") or None

    from fastapi import FastAPI

    app = FastAPI(
        title="三國志略 API",
        description="Histrategy — Multiplayer Three Kingdoms Strategy Game Engine API",
        version="0.3.0",
    )

    # ── Database initialization ─────────────────────────
    try:
        from histrategy.db.connection import init_db

        init_db()
    except Exception as _db_err:
        import logging as _logging

        _logging.getLogger("histrategy").warning(f"DB init skipped: {_db_err}")

    # ─── Static File Routes ─────────────────────────────

    @app.get("/")
    def root():
        """Serve the web client."""
        import os as _os

        from fastapi.responses import FileResponse

        web_dir = _os.path.join(_os.path.dirname(__file__), "..", "web")
        return FileResponse(_os.path.join(web_dir, "index.html"))

    @app.get("/manual")
    def manual():
        """Serve the player manual."""
        import os as _os

        from fastapi.responses import FileResponse

        web_dir = _os.path.join(_os.path.dirname(__file__), "..", "web")
        return FileResponse(_os.path.join(web_dir, "manual.html"))

    @app.get("/css/{path:path}")
    def serve_css(path: str):
        """Serve CSS files."""
        import os as _os

        from fastapi.responses import FileResponse

        web_dir = _os.path.join(_os.path.dirname(__file__), "..", "web")
        return FileResponse(_os.path.join(web_dir, "css", path))

    @app.get("/js/{path:path}")
    def serve_js(path: str):
        """Serve JavaScript files."""
        import os as _os

        from fastapi.responses import FileResponse

        web_dir = _os.path.join(_os.path.dirname(__file__), "..", "web")
        return FileResponse(_os.path.join(web_dir, "js", path))

    @app.get("/images/{path:path}")
    def serve_images(path: str):
        """Serve image files."""
        import os as _os

        from fastapi.responses import FileResponse

        web_dir = _os.path.join(_os.path.dirname(__file__), "..", "web")
        return FileResponse(_os.path.join(web_dir, "images", path))

    @app.get("/mp")
    def serve_multiplayer_page():
        """Serve the multiplayer web client."""
        import os as _os

        from fastapi.responses import FileResponse

        web_dir = _os.path.join(_os.path.dirname(__file__), "..", "web")
        return FileResponse(_os.path.join(web_dir, "mp.html"))

    # ─── Health ─────────────────────────────────────────

    from fastapi import Body, Header  # used by the telemetry endpoints below

    @app.get("/api/health")
    def health():
        """Health check: LLM availability, engine mode, DB type."""
        llm_available = False
        llm_provider_name = _llm_provider or "none"
        llm_debug: dict[str, Any] = {}
        if _llm_provider:
            from histrategy.llm.adapter import LLMAdapter

            try:
                adapter = LLMAdapter(provider=_llm_provider)
                llm_available = adapter.is_available
                # 只暴露"能不能用"与非敏感元数据。2026-10-21 起移除了
                # key_prefix / key_length / api_base / env_key_* ——
                # /api/health 是公开端点（经网关也无需登录），
                # 之前会把密钥前缀、长度、上游地址和 DB 主机直接吐给任何人。
                llm_debug = {
                    "provider_name": adapter.provider_name,
                    "model": adapter.model,
                }
            except Exception as e:
                llm_debug = {"error": f"{type(e).__name__}: {e}"}

        # v2 engine is always available (histrategy-engine is a hard dependency)
        v2_available = True
        v2_error = None

        # Detect active engine mode
        from histrategy.engine.engine_switch import detect_engine_mode

        config_engine = detect_engine_mode().value

        # DB type detection
        try:
            from histrategy.db.connection import _IS_SQLITE as _sqlite_flag

            db_type = "sqlite" if _sqlite_flag else "postgres"
        except Exception:
            db_type = "unknown"

        return {
            "status": "ok",
            "llm": {
                "available": llm_available,
                "provider": llm_provider_name,
                "debug": llm_debug,
            },
            "engine": {
                "version": config_engine,
                "config_engine": config_engine,
                "v2_available": v2_available,
                "v2_error": v2_error,
            },
            "db": {
                "type": db_type,
            },
            # Per-process SSE lifecycle — the only way to see whether phone
            # clients are losing the chronicle. Counters reset on redeploy;
            # `railway logs | grep [sse]` has the per-event detail.
            "sse": dict(_SSE_STATS),
        }

    @app.post("/api/telemetry/event")
    def api_telemetry_event(
        body: dict = Body(...),  # noqa: B008
        user_agent: str | None = Header(None, alias="User-Agent"),
    ):
        """Record which UI affordance the player used (button vs Enter key).

        Why: Enter was bound to "send", so free-text turns and Enter-bound turns
        were indistinguishable — "players prefer writing" could equally be
        "Enter was the shortest path". One row per interaction, keyed by room so
        it can be joined to game_participation for a per-player view.

        Unauthenticated by necessity (a sendBeacon cannot set an Authorization
        header); every field is bounded and the endpoint is fire-and-forget.
        """
        event = str(body.get("event") or "").strip()[:40]
        if not event:
            return {"ok": False, "error": "event required"}
        try:
            text_len = int(body.get("text_len") or 0)
        except (TypeError, ValueError):
            text_len = 0
        meta = body.get("meta")
        try:
            meta_s = _json.dumps(meta, ensure_ascii=False)[:2000] if meta else "{}"
        except (TypeError, ValueError):
            meta_s = "{}"
        ua = user_agent or ""
        try:
            from histrategy.server.room_manager import detect_device_type

            device = detect_device_type(ua)
        except Exception:  # noqa: BLE001 — telemetry must never fail the request
            device = "unknown"
        from histrategy.db.connection import execute_write as _execute_write

        _execute_write(
            "INSERT INTO event_tracks "
            "(id, room_id, faction_id, quarter_number, event, text_len, device, lang, meta, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                uuid.uuid4().hex,
                str(body.get("room_id") or "")[:64],
                str(body.get("faction_id") or "")[:32],
                body.get("quarter_number") if isinstance(body.get("quarter_number"), int) else None,
                event,
                max(0, min(text_len, 100000)),
                device,
                str(body.get("lang") or "")[:8],
                meta_s,
                _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
            ),
        )
        _log.info(
            "[ui-event] %s room=%s faction=%s len=%s device=%s",
            event,
            body.get("room_id"),
            body.get("faction_id"),
            text_len,
            device,
        )
        return {"ok": True}

    @app.post("/api/telemetry/sse")
    def api_telemetry_sse(body: dict = Body(...)):  # noqa: B008
        """Client-side report of a dead chronicle stream.

        The server usually notices a dropped socket itself, but a phone that is
        force-closed or suspended sends no FIN we can attribute. The portal
        posts here (sendBeacon) when its own fallback fires, so the two sides
        can be compared instead of assumed.
        """
        _SSE_STATS["client_reported"] = _SSE_STATS.get("client_reported", 0) + 1
        _log.warning(
            "[sse-client] reason=%s device=%s chunks=%s elapsed_ms=%s room=%s turn=%s",
            body.get("reason"),
            body.get("device"),
            body.get("chunks"),
            body.get("elapsed_ms"),
            body.get("room_id"),
            body.get("turn"),
        )
        return {"ok": True}

    # ═══════════════════════════════════════════════════════════
    # Multiplayer Room API (/api/rooms)
    #
    # PostgreSQL-persisted room-based multiplayer (symmetric, DB-backed).
    # Survives pod restarts. Auth handled by orchestrator proxy (X-User-Id header).
    # ═══════════════════════════════════════════════════════════

    from fastapi import Body, Header

    @app.post("/api/rooms")
    def api_create_room(
        body: dict = Body(...),  # noqa: B008
        x_user_id: str = Header(default="", alias="X-User-Id"),
        user_agent: str = Header(default="", alias="User-Agent"),
    ):
        """Create a multiplayer room.

        pre_assigned = {"cao": "张三", "shu": "李四"}
        → Host pre-assigns factions; each player gets a join link.
        → Unassigned factions become AI NPCs.

        Orchestrator proxy injects X-User-Id header (real user UUID).
        """
        from histrategy.server.room_manager import create_room, detect_browser, detect_device_type

        # Prefer X-User-Id (injected by orchestrator proxy) over body user_id
        pre_assigned = body.get("pre_assigned")
        if not pre_assigned:
            return {
                "ok": False,
                "error": 'pre_assigned is required — e.g. {"cao": "张三", "shu": "李四"}',
            }

        metadata = dict(body.get("metadata") or {})
        metadata["device_type"] = detect_device_type(user_agent)
        metadata["browser"] = detect_browser(user_agent)

        result = create_room(
            scenario=body.get("scenario_id") or body.get("scenario", "three-kingdoms"),
            pre_assigned=pre_assigned,
            metadata=metadata,
            host_user_id=x_user_id,
        )
        # H40: 山河鼎革软下线 — 创建被拒时返回 409 + 自建引导
        if result.get("code") == "SCENARIO_RETIRED":
            from fastapi.responses import JSONResponse

            return JSONResponse(status_code=409, content=result)
        return result

    @app.post("/api/rooms/{room_id}/decide")
    def api_submit_decision(room_id: str, body: dict = Body(...)):  # noqa: B008
        """Submit this quarter's decision."""
        from histrategy.server.room_manager import submit_decision

        decision = body.get("decision", "").strip()
        if not decision:
            from fastapi.responses import JSONResponse

            return JSONResponse(
                status_code=400,
                content={"ok": False, "error": "decision is required (cannot be empty)"},
            )

        return submit_decision(
            room_id,
            body.get("faction_id", ""),
            decision,
            # advisor-first 埋点：玩家这一轮选了哪个选项（top|bottom|custom）。
            # 旧前端不传 → 记为 "direct"（玩家自由文本直接提交）。
            option=str(body.get("option", "") or ""),
        )

    @app.get("/api/rooms/{room_id}/narrative-stream")
    def api_narrative_stream(room_id: str, quarter: int = 0):
        """Stream global narrative for a room's latest quarter via SSE.

        After /decide returns, the frontend connects here to receive
        the global_narrative as Server-Sent Events for typewriter rendering.
        If quarter=0, the latest quarter's narrative is streamed.
        """
        from fastapi.responses import StreamingResponse

        from histrategy.db.models import get_quarter_turns

        # Fetch the latest turn's narrative (room existence is implied by turns)
        turns = get_quarter_turns(room_id, limit=1)
        if not turns:
            return StreamingResponse(
                _sse_error("No turns found"),
                media_type="text/event-stream",
            )

        latest = turns[0]
        narratives_raw = _safe_json_loads(latest.get("narratives"), {})
        global_narrative = narratives_raw.get("global", "") if isinstance(narratives_raw, dict) else ""

        # If narrative already exists in DB, stream it as a single chunk
        # (this covers the case where LLM already generated it)
        if global_narrative and global_narrative.strip():

            async def _serve_cached():
                # Split into paragraphs for visual pacing
                for paragraph in global_narrative.split("\n"):
                    if paragraph.strip():
                        yield f"data: {paragraph}\n\n"
                yield "data: [DONE]\n\n"

            return StreamingResponse(
                _serve_cached(),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                },
            )

        # No narrative yet — stream a graceful fallback (not the misleading "叙事生成中")
        async def _serve_fallback():
            lang = "zh"  # Default; room_id-based lang detection would require extra DB call
            yield (
                "data: 本回合尚未推演完成，请刷新页面查看最新状态。若问题持续，请重新下达政令。\n\n"
                if lang == "zh"
                else "data: This turn has not been resolved yet. Please refresh the page. If the problem persists, please re-issue your command.\n\n"
            )
            yield "data: [DONE]\n\n"

        return StreamingResponse(
            _serve_fallback(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/api/rooms/{room_id}/narrative-live-stream")
    def api_narrative_live_stream(room_id: str, quarter: int | None = None):
        """Stream or replay the chronicle for the requested settled quarter."""
        from fastapi.responses import StreamingResponse

        from histrategy.db.models import load_room
        from histrategy.server.room_manager import stream_and_persist_narrative

        room = load_room(room_id)
        if not room:
            return StreamingResponse(_sse_error("Room not found"), media_type="text/event-stream")

        def _sse():
            # Generation runs in a worker thread so the response can emit a
            # heartbeat while the model is still silent. Two phones-per-100 on
            # mobile networks drop a stream that sends nothing for a minute;
            # ": ping" every 10s keeps it alive AND lets the client tell
            # "model is slow" from "link is dead".
            import json as _json
            import queue as _queue
            import threading as _threading

            t0 = _time.time()
            chunks = 0
            nbytes = 0
            completed = False
            device = _sse_device(room)
            _SSE_STATS["started"] += 1
            _log.info("[sse] start room=%s device=%s", room_id, device)

            q: _queue.Queue = _queue.Queue()  # unbounded: producer must finish so the narrative persists
            _END = object()

            def _produce():
                try:
                    for chunk in stream_and_persist_narrative(room, quarter):
                        if chunk:
                            q.put(chunk)
                except BaseException as exc:  # noqa: BLE001 — forwarded to the client
                    q.put(exc)
                finally:
                    q.put(_END)

            _threading.Thread(target=_produce, daemon=True, name=f"sse-{room_id[:8]}").start()
            try:
                while True:
                    try:
                        item = q.get(timeout=_SSE_HEARTBEAT_S)
                    except _queue.Empty:
                        _SSE_STATS["heartbeats"] += 1
                        yield ": ping\n\n"
                        continue
                    if item is _END:
                        break
                    if isinstance(item, BaseException):
                        _SSE_STATS["errored"] += 1
                        _log.warning("[sse] error room=%s device=%s err=%s", room_id, device, item)
                        yield f"data: {_json.dumps({'error': str(item)}, ensure_ascii=False)}\n\n"
                        break
                    chunks += 1
                    nbytes += len(item)
                    _SSE_STATS["chunks"] += 1
                    _SSE_STATS["bytes"] += len(item)
                    yield f"data: {_json.dumps(item, ensure_ascii=False)}\n\n"
                completed = True
                yield "data: [DONE]\n\n"
            finally:
                dur_ms = int((_time.time() - t0) * 1000)
                if completed:
                    _SSE_STATS["completed"] += 1
                    _log.info(
                        "[sse] done room=%s device=%s chunks=%d bytes=%d dur_ms=%d",
                        room_id,
                        device,
                        chunks,
                        nbytes,
                        dur_ms,
                    )
                else:
                    # Socket died (network drop, tab closed, phone powered off).
                    # The narrative still finishes in the worker and is persisted,
                    # so the client can recover it from /turns — see the portal's
                    # stream fallback.
                    _SSE_STATS["client_aborted"] += 1
                    _log.warning(
                        "[sse] aborted room=%s device=%s chunks=%d bytes=%d dur_ms=%d after_first_chunk=%s",
                        room_id,
                        device,
                        chunks,
                        nbytes,
                        dur_ms,
                        chunks > 0,
                    )

        return StreamingResponse(
            _sse(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/api/rooms/{room_id}/advisor")
    def api_advisor(room_id: str, faction_id: str = "", goal: str = "", lang: str = ""):
        """Return structured strategic advice as JSON.

        Manual trigger via 军师 button. Returns:
          {ok, analysis, suggestions: [{title, description, command}]}

        The 'command' field in each suggestion is a ready-to-execute
        decree that bypasses keyword parsing — the player can send it
        directly as their /decide input.

        Optional `goal` query param: the player's stated strategic goal from
        the input box. When provided, the advisor evaluates its feasibility
        and tailors (or rejects) the three strategies accordingly.
        """
        from histrategy.llm.adapter import LLMAdapter
        from histrategy.server.room_manager import _get_room

        try:
            room = _get_room(room_id)
        except Exception:
            return {"ok": False, "error": "Room not found"}

        if not room:
            return {"ok": False, "error": "Room not found"}

        fid = faction_id
        if not fid:
            human_slots = list(room.human_slots())
            fid = human_slots[0].faction_id if human_slots else ""

        if not fid:
            return {"ok": False, "error": "No faction found"}

        ws = room.world_state
        if not ws:
            return {"ok": False, "error": "Failed to load game state"}

        faction = ws.factions.get(fid)
        if not faction:
            return {"ok": False, "error": f"Faction {fid} not found"}

        # Build context (same as advisor-stream)
        turn_summaries = getattr(room, "turn_summaries", [])[-6:]
        chronicle = []
        for ts in turn_summaries:
            outcome = ts.get("outcome_summary", "")
            chronicle.append(outcome[:300])

        # ── Previous advisor suggestions (avoid repetition) ──
        prev_suggestions = getattr(room, "_last_advisor_suggestions", None)
        prev_titles = [s.get("title", "") for s in (prev_suggestions or [])]

        perceived = {}
        for ofid, of in ws.factions.items():
            if ofid == fid or not getattr(of, "is_active", True):
                continue
            perceived[ofid] = {
                "name": of.name,
                "strength": getattr(of, "strength_actual", 0),
                "territories": len(list(getattr(of, "territories", []))),
                "is_border": _faction_is_border(ws, fid, ofid),
                "is_allied": getattr(of, "relations", {}).get(fid, 0) >= 50,
            }

        terr_names = []
        for tid in list(getattr(faction, "territories", [])):
            t = ws.territories.get(tid) if hasattr(ws, "territories") else None
            terr_names.append(getattr(t, "name", tid) if t else tid)

        local_state = {
            "turn": ws.turn_number,
            "year": ws.year,
            "season": getattr(ws.season, "cn", str(ws.season)),
            "faction_id": fid,
            "scenario": getattr(room, "scenario", ""),
            "my": {
                "strength": getattr(faction, "strength_actual", 0),
                "treasury": faction.treasury,
                "food": faction.food,
                "morale": getattr(faction, "morale_actual", 50),
                "territories": terr_names,
                "population": getattr(faction, "population", 0),
                "tax_rate": getattr(faction, "tax_rate", 0.3),
            },
            "perceived": perceived,
            "chronicle": chronicle,
            "previous_suggestions": prev_titles,
        }
        personality = {
            "name": faction.name,
            "aggression": getattr(faction, "aggression", 0.5),
            "caution": getattr(faction, "caution", 0.5),
        }

        try:
            llm = LLMAdapter()
        except Exception:
            llm = None

        if not llm or not llm.is_available:
            from histrategy.llm.advisor import StrategicAdvisor

            lang_meta = _resolve_advisor_lang(lang, room)
            advisor = StrategicAdvisor(llm, language=lang_meta, scenario=room.scenario)
            result = advisor._offline_structured(local_state, personality)
            result["ok"] = True
            return result

        from histrategy.llm.advisor import StrategicAdvisor

        lang_meta = getattr(room, "metadata", {}).get("lang", "zh")
        if hasattr(llm, "set_room_context"):
            llm.set_room_context(room.id, room.quarter_number + 1, room.scenario, lang=lang_meta)
        advisor = StrategicAdvisor(llm, language=lang_meta, scenario=room.scenario)
        result = advisor.advise_player_structured(local_state, personality=personality, goal=goal)
        result["ok"] = True

        # ── Store suggestions to avoid repetition next call ──
        room._last_advisor_suggestions = result.get("suggestions", [])

        return result

    @app.get("/api/rooms/{room_id}/advisor-stream")
    def api_advisor_stream(room_id: str, faction_id: str = "", goal: str = "", lang: str = ""):
        """Stream AI advisor advice (军师进言) via SSE.

        Uses recent 3-4 turn_summaries + current faction state to generate
        strategic advice. Streams via SSE for typewriter rendering.
        Rate-limited: client should throttle (once per turn recommended).
        """
        from fastapi.responses import StreamingResponse

        from histrategy.llm.adapter import LLMAdapter
        from histrategy.server.room_manager import _get_room

        try:
            room = _get_room(room_id)
        except Exception:
            return StreamingResponse(
                _sse_error("Room not found"),
                media_type="text/event-stream",
            )

        if not room:
            return StreamingResponse(
                _sse_error("Room not found"),
                media_type="text/event-stream",
            )

        # Determine faction — default to first human slot
        fid = faction_id
        if not fid:
            human_slots = list(room.human_slots())
            fid = human_slots[0].faction_id if human_slots else ""

        if not fid:
            return StreamingResponse(
                _sse_error("No faction found"),
                media_type="text/event-stream",
            )

        # Get world state and faction info
        ws = room.world_state
        if not ws:
            return StreamingResponse(
                _sse_error("Failed to load game state"),
                media_type="text/event-stream",
            )

        faction = ws.factions.get(fid)
        if not faction:
            return StreamingResponse(
                _sse_error(f"Faction {fid} not found"),
                media_type="text/event-stream",
            )

        # Build context from recent turn summaries → chronicle (what _build_context reads)
        turn_summaries = getattr(room, "turn_summaries", [])[-4:]
        chronicle = []
        for ts in turn_summaries:
            year = ts.get("year", "?")
            season = ts.get("season", "?")
            outcome = ts.get("outcome_summary", "")
            decision = ts.get("decision", "")
            chronicle.append(f"{year}年{season}: {decision[:60]} → {outcome}"[:180])

        # Perceived rival factions (schema consumed by StrategicAdvisor._build_context)
        perceived = {}
        for ofid, of in ws.factions.items():
            if ofid == fid or not getattr(of, "is_active", True):
                continue
            perceived[ofid] = {
                "name": of.name,
                "strength": getattr(of, "strength_actual", 0),
                "territories": len(list(getattr(of, "territories", []))),
                "is_border": _faction_is_border(ws, fid, ofid),
                "is_allied": getattr(of, "relations", {}).get(fid, 0) >= 50,
            }

        # Map territory ids → names
        terr_names = []
        for tid in list(getattr(faction, "territories", [])):
            t = ws.territories.get(tid) if hasattr(ws, "territories") else None
            terr_names.append(getattr(t, "name", tid) if t else tid)

        local_state = {
            "turn": ws.turn_number,
            "year": ws.year,
            "season": getattr(ws.season, "cn", str(ws.season)),
            "faction_id": fid,
            "scenario": getattr(room, "scenario", ""),
            "my": {
                "strength": getattr(faction, "strength_actual", 0),
                "treasury": faction.treasury,
                "food": faction.food,
                "morale": getattr(faction, "morale_actual", 50),
                "territories": terr_names,
                "population": getattr(faction, "population", 0),
                "tax_rate": getattr(faction, "tax_rate", 0.3),
            },
            "perceived": perceived,
            "chronicle": chronicle,
        }
        personality = {
            "name": faction.name,
            "aggression": getattr(faction, "aggression", 0.5),
            "caution": getattr(faction, "caution", 0.5),
        }

        # Get LLM adapter
        try:
            llm = LLMAdapter()
        except Exception:
            llm = None

        if not llm or not llm.is_available:
            return StreamingResponse(
                _sse_error("LLM not available"),
                media_type="text/event-stream",
            )

        from histrategy.llm.advisor import StrategicAdvisor

        # 语言优先级：页面传来的 lang > 房间 metadata.lang > zh。
        # 旧实现只读房间 metadata 且**根本没接收 lang 参数**，前端发的 &lang=en 被
        # FastAPI 静默忽略 —— 于是"英文页面上的军师说中文"，且房间元数据一旦缺失
        # 就没有任何纠正手段。
        lang_meta = _resolve_advisor_lang(lang, room)

        if hasattr(llm, "set_room_context"):
            llm.set_room_context(room.id, room.quarter_number + 1, room.scenario, lang=lang_meta)
        advisor = StrategicAdvisor(llm, language=lang_meta, scenario=room.scenario)

        # Sync generator (runs in FastAPI's threadpool — does NOT block the event
        # loop like an async def wrapping a blocking LLM stream would). This mirrors
        # the narrative-live-stream endpoint and prevents bursty/truncated flushing
        # through the orchestrator SSE proxy.
        def _stream_advice():
            import json as _json_adv

            # Structured 三策/Three Strategies format so the frontend can parse
            # the stream into clickable option cards (click → fill the input box).
            is_en = lang_meta.startswith("en")
            # ── 注入玩家目标（玩家在输入框写的文字）──
            goal_prefix = ""
            if goal and goal.strip():
                if is_en:
                    goal_prefix = (
                        f'The commander has stated this goal: "{goal.strip()}".\n'
                        "Evaluate its FEASIBILITY first — if it targets a city/faction "
                        "that does not exist on this map, or is wildly beyond our strength, "
                        "say so plainly and do NOT invent a path to an impossible goal. "
                        "If feasible, tailor all three strategies around it.\n\n"
                    )
                else:
                    goal_prefix = (
                        f"主公当前提出的目标是：「{goal.strip()}」。\n"
                        "请先评估此目标的可行性。若该目标指向的城池/势力根本不存在于当前地图，"
                        "或远超我方当前实力，必须明确点破，切勿为不可能的目标编造实现路径。"
                        "若目标可行，则三条建议应围绕该目标展开。\n\n"
                    )
            # ← 必须在 if/else 之外求值：中文分支同样要用它
            # 只有玩家**确实写了东西**才索要第 4 块 —— 输入框为空时没有"原话"可解析，
            # 让模型凭空编一个"你的决策"反而会削弱这一块的可信度（也更费 token）。
            custom_block = _advisor_first_enabled(room.scenario) and bool(goal and goal.strip())
            if is_en:
                base = (
                    f"Advise me as the war councilor of {faction.name}: first, analyze "
                    f"the current strategic situation in 2-3 sentences of vivid prose, "
                    f"then provide two actionable strategies (one bold, one cautious) considering relative "
                    f"strength and recent developments.\n"
                    f"Output STRICTLY in this format (one blank line between strategies), "
                    f"where 'Decree:' is a single executable command the player can "
                    f"copy-paste and send directly:\n\n"
                    # PRD D1: two council plans (Upper/Lower) + the player's own plan block.
                    f"【Upper Strategy】<title, max 8 words>\nDecree: <one executable command>\n\n"
                    f"【Lower Strategy】<title, max 8 words>\nDecree: <one executable command>\n"
                    f"LANGUAGE: write the analysis, the titles AND every Decree in English. "
                    f"Do not output Chinese characters anywhere."
                )
                extra = (
                    "\n【Your Plan】<one line: how you interpreted the commander, naming any "
                    "ambiguity>\nDecree: <concrete decree 1>\nDecree: <concrete decree 2, may be multiple>"
                    if custom_block
                    else ""
                )
            else:
                base = (
                    f"请以我（{faction.name}）的军师身份进言：先用2-3句文言简析当前形势，"
                    f"再给出两条可执行的策略（一进取、一稳健），务必兼顾敌我实力对比与近期战况。\n"
                    f"严格按以下格式输出（每条策略之间空一行），"
                    f"其中「策令：」后必须是一句玩家可直接照抄发送的具体政令：\n\n"
                    # PRD §D1：军师给**两条**方案（上策/下策），第三条选项是"玩家决策解析"。
                    # 不再要中策 —— 选项过多反而增加决策负担，且与已批准设计不符。
                    f"【上策】〈不超过8字的标题〉\n策令：〈一句可直接执行的政令〉\n\n"
                    f"【下策】〈不超过8字的标题〉\n策令：〈一句可直接执行的政令〉"
                )
                extra = (
                    "\n\n【玩家决策解析】〈一句话说出你如何理解主公的原话，把模糊之处说破〉\n"
                    "策令：〈具体政令一〉\n策令：〈具体政令二，可多行〉"
                    if custom_block
                    else ""
                )
            query = goal_prefix + base + extra

            # JSON-encode each chunk so newlines in the structured format survive
            # SSE framing (the frontend does JSON.parse then concatenates). Same
            # robust framing as narrative-live-stream.
            def _structured_frame_dict(full_text: str) -> dict | None:
                """把整段进言转成结构化帧（analysis/intercepts/strategies）。

                在 [DONE] 之前多发这一帧，前端即可直接消费三策与拦截解释，
                不必再各自正则解析同一份文本（前后端两份实现必然漂移）。
                旧前端对非字符串帧会 `continue` 跳过，因此**先发帧不会破坏线上**。
                """
                try:
                    from histrategy.llm.advisor_strategies import build_structured_advice

                    frame = build_structured_advice(full_text)
                    if not frame.get("parsed") and not frame.get("intercepts"):
                        return None  # 没解析出东西就不发，让前端继续走文本解析
                    return frame
                except Exception:
                    _log.warning("advisor structured frame failed", exc_info=True)
                    return None

            def _parsed_commands_frame(frame_dict: dict) -> str | None:
                """把各选项的政令解析成结构化 commands，随流补发一帧。

                为什么要在这里做（而不是等 /command 回包）：玩家在**做决策的那一刻**
                就该看到"我这条会被理解成什么"，而不是提交之后才知道 ——
                "我的令被静默理解成别的"正是这套决策流要治的病。
                各选项并行解析（ThreadPoolExecutor），失败只丢该条、不影响整条流。
                """
                try:
                    from histrategy.llm.advisor_strategies import parse_option_commands

                    parsed = parse_option_commands(
                        frame_dict,
                        fid,
                        llm,
                        scenario=room.scenario,
                        world_state=ws,
                    )
                    if not parsed:
                        return None
                    return f"data: {_json_adv.dumps(parsed, ensure_ascii=False)}\n\n"
                except Exception:
                    _log.warning("parsed_commands frame failed", exc_info=True)
                    return None

            def _emit_structured(frame_dict: dict | None) -> list[str]:
                """发结构化帧 + 紧随其后的 parsed commands 帧（都在 [DONE] 之前）。"""
                if not frame_dict:
                    return []
                out = [f"data: {_json_adv.dumps(frame_dict, ensure_ascii=False)}\n\n"]
                pc = _parsed_commands_frame(frame_dict)
                if pc:
                    out.append(pc)
                return out

            try:
                acc: list[str] = []
                for chunk in advisor.advise_player_stream(local_state, personality=personality, query=query):
                    if chunk:
                        acc.append(chunk)
                        yield f"data: {_json_adv.dumps(chunk, ensure_ascii=False)}\n\n"
                for chunk in _emit_structured(_structured_frame_dict("".join(acc))):
                    yield chunk
                yield "data: [DONE]\n\n"
            except Exception:
                fallback = advisor._offline_advice(local_state, query)
                yield f"data: {_json_adv.dumps(fallback, ensure_ascii=False)}\n\n"
                for chunk in _emit_structured(_structured_frame_dict(fallback)):
                    yield chunk
                yield "data: [DONE]\n\n"

        return StreamingResponse(
            _stream_advice(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/api/rooms/{room_id}/status")
    def api_room_status(room_id: str, faction_id: str = ""):
        """Get room status."""
        from histrategy.server.room_manager import get_room_status

        fid = faction_id if faction_id else None
        return get_room_status(room_id, fid)

    @app.get("/api/rooms/{room_id}/turns")
    def api_room_turns(room_id: str):
        """Return all quarter_turn records with turn_deltas and policy_state per quarter."""
        from histrategy.db.models import get_policies_by_quarter, get_quarter_turns, get_turn_deltas
        from histrategy.server.room_manager import _get_faction_names, _get_room

        raw_turns = get_quarter_turns(room_id, limit=10000)

        # Pre-fetch npc_only faction IDs for filtering
        npc_only_ids: set[str] = set()
        try:
            from histrategy.server.room_manager import _get_npc_only_ids

            npc_only_ids = _get_npc_only_ids(room_id)
        except Exception:
            pass  # Non-critical; if lookup fails, show all factions

        turns = []
        for row in raw_turns:
            qn = row["quarter_number"]

            # Fetch turn deltas for this quarter
            raw_deltas = get_turn_deltas(room_id, qn)
            deltas = {}
            for d in raw_deltas:
                fid = d["faction_id"]
                if fid in npc_only_ids:
                    continue  # npc_only factions are never displayed (see state_changes filter)
                if fid not in deltas:
                    deltas[fid] = []
                deltas[fid].append(
                    {
                        "delta_type": d["delta_type"],
                        "old_value": d["old_value"],
                        "new_value": d["new_value"],
                        "delta": d["delta"],
                        "reason": d.get("reason", ""),
                        "source": d.get("source", ""),
                    }
                )

            # Fetch policies for this quarter
            raw_policies = get_policies_by_quarter(room_id, qn)
            policies = {}
            for p in raw_policies:
                fid = p["faction_id"]
                if fid not in policies:
                    policies[fid] = {}
                policies[fid][p["policy_name"]] = {
                    "policy_type": p["policy_type"],
                    "policy_level": p.get("policy_level", 1),
                    "params": _safe_json_loads(p.get("params")),
                    "status": p.get("status", "active"),
                }

            # Filter NPC-only factions from decisions & narratives
            raw_fd = _safe_json_loads(row.get("faction_decisions")) or {}
            raw_narr = _safe_json_loads(row.get("narratives")) or {}
            fd_filtered = {fid: v for fid, v in raw_fd.items() if fid not in npc_only_ids} if npc_only_ids else raw_fd
            narr_filtered = (
                {fid: v for fid, v in raw_narr.items() if fid not in npc_only_ids} if npc_only_ids else raw_narr
            )

            # Filter NPC-only factions from state_changes as well.
            # V3's _extract_state_changes() now EMBEDS faction_stats directly in
            # state_changes, which made the npc_only filter on the game_state
            # fallback below dead code — so npc_only factions (e.g. sextus_pompey)
            # leaked into the shared page's 势力资源 table, rendered with their
            # raw internal ID because they have no display name.
            raw_sc = _safe_json_loads(row.get("state_changes")) or {}
            if npc_only_ids and isinstance(raw_sc, dict):
                sc_filtered = {k: v for k, v in raw_sc.items() if k not in npc_only_ids}
                if isinstance(sc_filtered.get("faction_stats"), dict):
                    sc_filtered["faction_stats"] = {
                        fid: v for fid, v in sc_filtered["faction_stats"].items() if fid not in npc_only_ids
                    }
                raw_sc = sc_filtered

            turn = {
                "quarter_number": qn,
                "year": row["year"],
                "season": row["season"],
                "faction_decisions": fd_filtered,
                "narratives": narr_filtered,
                "state_changes": raw_sc,
                "token_usage": _safe_json_loads(row.get("token_usage")),
                "turn_deltas": deltas,
                "policies": policies,
            }

            # Merge faction stats — only if not already present from turn save
            # (V3 _extract_state_changes now embeds faction_stats directly)
            try:
                from histrategy.db.models import get_latest_game_states
                from histrategy.server.room_manager import _get_npc_only_ids

                existing_sc = turn.get("state_changes") or {}
                if not existing_sc.get("faction_stats"):
                    gs_rows = get_latest_game_states(room_id, qn)
                    faction_stats = {}
                    for gs in gs_rows:
                        fid = gs["faction_id"]
                        if fid in npc_only_ids:
                            continue  # Skip npc_only factions (e.g. sextus_pompey)
                        faction_stats[fid] = {
                            "population": gs.get("population", 0),
                            "troops": gs.get("troops", 0),
                            "food": gs.get("food", 0),
                            "treasury": gs.get("treasury", 0),
                            "morale": gs.get("morale", 0),
                            "territories": len(_safe_json_loads(gs.get("territories", "[]")) or []),
                        }
                    if faction_stats:
                        if not turn["state_changes"]:
                            turn["state_changes"] = {}
                        turn["state_changes"]["faction_stats"] = faction_stats
            except Exception:
                pass  # Non-critical; don't break turns response if game_state query fails
            turns.append(turn)

        # Deduplicate by quarter_number (keep first occurrence) then sort
        seen_quarters = set()
        deduped = []
        for t in turns:
            qn = t["quarter_number"]
            if qn not in seen_quarters:
                seen_quarters.add(qn)
                deduped.append(t)
        turns = deduped
        turns.sort(key=lambda t: t["quarter_number"])

        # Build faction_names from room
        room = _get_room(room_id)
        lang = getattr(room, "metadata", {}).get("lang", "zh") if getattr(room, "metadata", None) else "zh"
        fnames = _get_faction_names(room, lang=lang) if room else {}

        return {
            "room_id": room_id,
            "turns": turns,
            "count": len(turns),
            "faction_names": fnames,
            "npc_only_factions": sorted(npc_only_ids) if npc_only_ids else [],
        }

    @app.get("/api/rooms/{room_id}/state")
    def api_room_state(room_id: str):
        """Return game_state and policy_state for game restoration."""
        from fastapi.responses import JSONResponse

        from histrategy.db.models import get_active_policies, get_latest_game_states
        from histrategy.server.room_manager import _get_room

        room = _get_room(room_id)
        if not room:
            return JSONResponse(status_code=404, content={"error": "房间不存在"})

        quarter_number = room.quarter_number

        raw_states = get_latest_game_states(room_id, quarter_number)

        factions = []
        for row in raw_states:
            fid = row["faction_id"]
            policies_list = get_active_policies(room_id, fid)
            policies = {}
            for p in policies_list:
                policies[p["policy_name"]] = {
                    "policy_type": p["policy_type"],
                    "policy_level": p.get("policy_level", 1),
                    "params": _safe_json_loads(p.get("params")),
                    "status": p.get("status", "active"),
                }

            factions.append(
                {
                    "faction_id": fid,
                    "population": row["population"],
                    "troops": row["troops"],
                    "food": row["food"],
                    "treasury": row["treasury"],
                    "morale": row["morale"],
                    "territories": _safe_json_loads(row.get("territories"), default=[]),
                    "policies": policies,
                    "is_active": bool(row.get("is_active", 1)),
                }
            )

        return {
            "room_id": room_id,
            "quarter_number": quarter_number,
            "factions": factions,
        }

    # Batch room metadata — for lobby room list (avoids N+1 getRoomStatus calls)
    @app.post("/api/rooms/batch-status")
    def api_rooms_batch_status(body: dict = Body(...)):  # noqa: B008
        """Return lightweight room metadata for a list of room_ids.

        The lobby room list needs scenario / turns / is_public / year for many
        rooms at once. The frontend previously called /api/rooms/{id}/status
        N times (N+1); this endpoint resolves all rooms in a single query.
        """
        from histrategy.db.connection import execute

        room_ids = body.get("room_ids", [])
        if not isinstance(room_ids, list) or not room_ids:
            return {"rooms": []}
        room_ids = [str(r) for r in room_ids][:500]  # cap to avoid abuse
        placeholders = ",".join("?" for _ in room_ids)
        rows = execute(
            f"SELECT id, scenario, year, quarter_number, is_public FROM game_room WHERE id IN ({placeholders})",
            tuple(room_ids),
        )
        rooms = [
            {
                "room_id": r["id"],
                "scenario": r.get("scenario", ""),
                "year": r.get("year", 0),
                "quarter_number": r.get("quarter_number", 0),
                "is_public": bool(r.get("is_public", 0)),
            }
            for r in rows
        ]
        return {"rooms": rooms}

    # Publish / Unpublish
    @app.patch("/api/rooms/{room_id}/publish")
    def api_publish_room(room_id: str, body: dict = Body(...)):  # noqa: B008
        """Toggle room public/private. { public: true | false }

        Reads back from DB after write to ensure persistence.
        Also updates the in-memory room so subsequent save_room()
        calls (NPC pre-gen, etc.) don't overwrite is_public.
        """
        from fastapi.responses import JSONResponse

        from histrategy.db.connection import execute_one, execute_write
        from histrategy.server.room_manager import _get_room

        room = _get_room(room_id)
        if not room:
            return JSONResponse(status_code=404, content={"error": "Room not found"})

        is_public = bool(body.get("public", False))

        # 1. Update in-memory room (survives until next _get_room() reload)
        room.is_public = is_public

        # 2. Write to DB
        rows = execute_write(
            "UPDATE game_room SET is_public = ? WHERE id = ?",
            (1 if is_public else 0, room_id),
        )

        # 3. Read back from DB to verify (catches race conditions)
        verify = execute_one("SELECT is_public FROM game_room WHERE id = ?", (room_id,))
        if verify is None:
            return JSONResponse(
                status_code=500,
                content={"error": "Room vanished during publish"},
            )
        db_is_public = bool(verify.get("is_public", 0))

        if db_is_public != is_public:
            return JSONResponse(
                status_code=500,
                content={
                    "error": "Publish write didn't persist",
                    "expected": is_public,
                    "actual": db_is_public,
                },
            )

        return {
            "ok": True,
            "room_id": room_id,
            "is_public": is_public,
            "verified": True,
            "rows_affected": rows,
        }

    # ═══════════════════════════════════════════════════════════
    # Single-Player API (/api/single-player)
    #
    # Thin wrapper over the multiplayer room system.
    # Creates 1-human + N-AI rooms behind the scenes.
    # ═══════════════════════════════════════════════════════════

    @app.get("/api/single-player/{game_id}/status")
    def api_sp_status(game_id: str):
        """Single-player — get game status."""
        from histrategy.server.single_player import status

        return status(game_id)

    @app.get("/api/single-player/{game_id}/command-progress")
    def api_command_progress(game_id: str):
        """DEPRECATED: No longer polled by frontend since SSE narrative-live-stream was introduced.
        Returns empty progress — kept for backward compatibility with old clients."""
        return {"phase": "deprecated", "elapsed": 0, "detail": ""}

    @app.post("/api/single-player/{game_id}/command")
    def api_sp_command(game_id: str, body: dict = Body(...)):  # noqa: B008
        """Single-player — submit command (blocks until LLM resolution completes).

        Accepts optional suggestion_id for precompute intent cache lookup.
        """
        from histrategy.server.single_player import command

        return command(
            game_id,
            body.get("decision") or body.get("command", ""),
            lang=body.get("lang", "zh"),
            suggestion_id=body.get("suggestion_id"),
            # advisor-first 埋点：玩家选了哪个选项（top|bottom|custom|direct）
            option=str(body.get("option", "") or ""),
        )

    @app.post("/api/intent/precompute")
    def api_intent_precompute(body: dict = Body(...)):  # noqa: B008
        """Pre-compute intent_parse for a strategic suggestion.

        Fire-and-forget: returns immediately, caches result in background.
        When the user later clicks the suggestion and includes suggestion_id
        in the /command request, the cached parse is used for instant execution.

        Feature flag: HISTRATEGY_PRECOMPUTE_INTENT=true (disabled by default).
        When disabled, returns 200 but does nothing.
        """
        from histrategy.server.intent_cache import (
            _feature_enabled,
            precompute_and_cache,
        )
        from histrategy.server.room_manager import _get_room

        suggestion_id = body.get("suggestion_id", "").strip()
        command_text = body.get("command_text", "").strip()
        game_id = body.get("game_id", "").strip()
        faction_id = body.get("faction_id", "").strip()

        if not suggestion_id or not command_text:
            return {"ok": False, "error": "suggestion_id and command_text are required"}

        # Resolve faction_id and quarter_number from room
        room = _get_room(game_id) if game_id else None
        if room:
            if not faction_id:
                human_slots = list(room.human_slots())
                faction_id = human_slots[0].faction_id if human_slots else ""
            quarter = room.quarter_number
            room_id = room.id
        else:
            quarter = 0
            room_id = game_id or "unknown"

        if not _feature_enabled():
            return {
                "ok": True,
                "cached": False,
                "reason": "feature_disabled",
                "suggestion_id": suggestion_id,
            }

        if room is None:
            return {"ok": False, "error": "Game not found"}

        # Spawn background precompute
        llm = None
        try:
            from histrategy.llm.adapter import LLMAdapter

            llm = LLMAdapter()
            llm.set_room_context(room.id, room.quarter_number + 1, room.scenario,
                                 lang=getattr(room, "metadata", {}).get("lang", "zh"))
            if not llm.is_available:
                llm = None
        except Exception:
            llm = None

        precompute_and_cache(
            suggestion_id=suggestion_id,
            command_text=command_text,
            faction_id=faction_id,
            room_id=room_id,
            quarter_number=quarter,
            llm_adapter=llm,
            scenario=room.scenario if room else None,
            world_state=room.world_state if room else None,
        )

        return {
            "ok": True,
            "cached": False,
            "reason": "precomputing",
            "suggestion_id": suggestion_id,
        }

    @app.post("/api/single-player/start")
    def api_sp_start(
        body: dict = Body(...),  # noqa: B008
        x_user_id: str = Header(default="", alias="X-User-Id"),
        user_agent: str = Header(default="", alias="User-Agent"),
    ):
        """Single-player — start new game.

        `faction` 必填（2026-10-04）。此前默认值是硬编码的 `"shu"`，
        于是 `{"scenario": "rome-triumvirate"}` 这种缺 faction 的请求会拿到
        一个三国势力 id —— 罗马世界里没有 shu，结果返回一个
        `is_active: false`、0 兵 0 城 0 钱的空壳房间，且不报错。
        用户裁定：**必须传 faction，否则返回失败**（不要兜底成某个默认势力）。
        """
        from fastapi.responses import JSONResponse

        from histrategy.server.room_manager import detect_device_type
        from histrategy.server.single_player import start

        faction = str(body.get("faction") or "").strip()
        scenario = str(body.get("scenario") or "three-kingdoms").strip()

        if not faction:
            return JSONResponse(
                status_code=422,
                content={
                    "code": "FACTION_REQUIRED",
                    "error": "必须指定 faction（start 不再兜底成默认势力）。",
                    "hint": 'POST {"scenario": "rome-triumvirate", "faction": "antony"}',
                },
            )

        # 校验 faction 属于该剧本，否则同样拒绝（避免再出现"罗马房间里的三国势力"）
        try:
            from histrategy.engine.scenario_loader import ScenarioLoader

            declared = ScenarioLoader(scenario).declared_factions
        except Exception:
            declared = []
        if declared and faction not in declared:
            return JSONResponse(
                status_code=422,
                content={
                    "code": "UNKNOWN_FACTION",
                    "error": f"势力 {faction!r} 不属于剧本 {scenario!r}。",
                    "valid_factions": declared,
                },
            )

        result = start(
            faction=faction,
            scenario=scenario,
            language_style=body.get("language_style", "vernacular"),
            lang=body.get("lang", "zh"),
            device_type=detect_device_type(user_agent),
        )
        # H40: 山河鼎革软下线 — 创建被拒时返回 409 + 自建引导
        if result.get("code") == "SCENARIO_RETIRED":
            return JSONResponse(status_code=409, content=result)
        return result

    # ═══════════════════════════════════════════════════════════
    # Scenario Metadata API (/api/scenarios)
    # ═══════════════════════════════════════════════════════════

    @app.get("/api/scenarios/{scenario_id}/characters")
    def api_scenario_characters(scenario_id: str):
        """Return character knowledge data for a scenario (hover popup bios)."""
        import json
        import os

        # Try scenario-specific characters first, fall back to default
        scenario_path = os.path.join("scenarios", scenario_id, "knowledge", "characters.json")
        default_path = os.path.join("scenarios", "three-kingdoms", "knowledge", "characters.json")

        for path in [scenario_path, default_path]:
            if os.path.exists(path):
                with open(path) as f:
                    data = json.load(f)
                # Return minimal fields for hover popups
                chars = []
                for c in data:
                    chars.append(
                        {
                            "id": c.get("id", ""),
                            "name": c.get("name", ""),
                            "name_en": c.get("name_en", c.get("name", "")),
                            "faction": c.get("faction", ""),
                            "birth": c.get("birth"),
                            "death": c.get("death"),
                            "description": c.get("description", ""),
                            "description_en": c.get("description_en", ""),
                        }
                    )
                return {"scenario_id": scenario_id, "characters": chars, "count": len(chars)}

        return {"scenario_id": scenario_id, "characters": [], "count": 0}

    @app.get("/api/scenarios")
    def api_list_scenarios():
        """List all available scenarios with faction metadata."""
        from histrategy.engine.faction_slot import (
            FACTION_DISPLAY_TO_ID,
            FACTION_ID_TO_DISPLAY,
            PLAYABLE_FACTIONS,
        )
        from histrategy.engine.scenario_loader import ScenarioLoader

        # Known metadata for scenarios without scenario.toml
        _BUILTIN_META = {
            "three-kingdoms": {
                "name": "三國志略",
                "name_cn": "三國志略",
                "period": "公元207年 东汉末年",
                "start_year": 207,
                "epoch": "",
            },
            "nanming": {
                "name": "山河鼎革",
                "name_cn": "山河鼎革",
                "period": "公元1644年 明末清初",
                "start_year": 1644,
                "epoch": "",
            },
        }

        scenarios = []
        for sid in ScenarioLoader.list_scenarios():
            loader = ScenarioLoader(sid)
            cfg = loader._toml
            meta = cfg.get("meta", {})
            builtin = _BUILTIN_META.get(sid, {})

            # Determine playable faction IDs per scenario
            toml_available = set(meta.get("available", cfg.get("factions", {}).get("available", [])))
            # Map display IDs to internal IDs for TK scenario
            toml_available = {FACTION_DISPLAY_TO_ID.get(f, f) for f in toml_available}
            if not toml_available:
                # Fallback for TK: use PLAYABLE_FACTIONS
                toml_available = {FACTION_DISPLAY_TO_ID.get(f, f) for f in PLAYABLE_FACTIONS}

            factions_raw = loader.load_factions()
            faction_list = []
            for fname, fdata in factions_raw.items():
                playable = fname in toml_available
                # Determine display ID for backward compat
                display_id = FACTION_ID_TO_DISPLAY.get(fname, fname)
                if isinstance(fdata, dict):
                    faction_list.append(
                        {
                            "id": fname,
                            "display_id": display_id,
                            "name": fdata.get("name", fname),
                            "name_cn": fdata.get("name_cn", fdata.get("name", fname)),
                            "color": fdata.get("color", ""),
                            "playable": playable,
                        }
                    )
                else:
                    name = getattr(fdata, "name", fname)
                    faction_list.append(
                        {
                            "id": fname,
                            "display_id": display_id,
                            "name": name,
                            "name_cn": name,
                            "color": "",
                            "playable": playable,
                        }
                    )
            scenarios.append(
                {
                    "id": sid,
                    "name": meta.get("name") or builtin.get("name", sid),
                    "name_cn": meta.get("name_cn")
                    or meta.get("name")
                    or builtin.get("name_cn", builtin.get("name", sid)),
                    "period": meta.get("era") or builtin.get("period", ""),
                    "start_year": meta.get("start_year") or builtin.get("start_year", 0),
                    "epoch": meta.get("epoch") or builtin.get("epoch", ""),
                    "factions": faction_list,
                }
            )
        return {"ok": True, "scenarios": scenarios}

    @app.get("/api/scenarios/{scenario_id}/timeline")
    def api_scenario_timeline(scenario_id: str, year: int = 0, season: str = "", lang: str = "zh"):
        """Return historical events matching the given year+season.

        Used by the frontend to display "📜 历史对照" annotations
        after each turn — showing what actually happened in history
        at this point in time. Supports lang param for i18n.
        """
        from histrategy.engine.scenario_loader import ScenarioLoader

        loader = ScenarioLoader(scenario_id)
        events = loader.get_timeline_events(year, season)
        # When lang=en, return English title/description fields
        if lang.startswith("en"):
            events = [
                {
                    **e,
                    "title": e.get("title_en", e.get("title", "")),
                    "description": e.get("description_en", e.get("description", "")),
                }
                for e in events
            ]
        return {
            "ok": True,
            "scenario_id": loader.scenario_id,
            "year": year,
            "season": season,
            "events": events,
            "count": len(events),
            "has_timeline": len(events) > 0,
        }

    return app


# ─── Server Runner ───────────────────────────────────────────────


def run_server(host: str = "127.0.0.1", port: int = 8080, api_key: str | None = None):
    """Run the REST API server."""
    import os

    import uvicorn

    # Set API key from parameter or environment (provider-agnostic)
    if api_key:
        os.environ["LLM_API_KEY"] = api_key

    # Auto-detect provider — delegate to adapter, don't hardcode
    from histrategy.llm.adapter import detect_provider as _detect_provider

    _detected = _detect_provider()
    provider = _detected.get("name") or None

    app = create_app(llm_provider=provider)

    if provider:
        model = _detected.get("model", "unknown")
        print(f"🤖 LLM: {provider} ({model}) — 智能叙事引擎已启用")
    else:
        print("📴 LLM: 未检测到 API Key — 使用离线模式（关键字规则引擎）")
        print("   💡 设置: export DOUBAO_API_KEY='ark-...' 或 DEEPSEEK_API_KEY='sk-...'")

    uvicorn.run(app, host=host, port=port, log_level="info")

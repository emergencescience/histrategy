"""Shared room context and advisor workflows, independent of HTTP transport."""
from __future__ import annotations

import logging
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel

from histrategy.db.models import finish_advisor_request, start_advisor_request

_log = logging.getLogger("histrategy.sse")


class AdvisorRequest(BaseModel):
    faction_id: str = ""
    goal: str = ""
    lang: str = ""
    mode: Literal["council", "query"] = "council"


class AdvisorRequestError(ValueError):
    pass


@dataclass
class AdvisorContext:
    room: Any
    faction_id: str
    local_state: dict
    personality: dict
    advisor: Any
    available: bool


def _resolve_advisor_lang(query_lang: str, room) -> str:
    """Prefer the requested language, then room metadata, then Chinese."""
    q = (query_lang or "").strip().lower()
    if q:
        return q
    meta = getattr(room, "metadata", None) or {}
    try:
        return str(meta.get("lang") or "zh")
    except AttributeError:
        return "zh"


def _faction_is_border(ws: Any, faction_id: str, other_id: str) -> bool:
    """Determine whether two factions have adjacent territories."""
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


def prepare_advisor(room_id: str, request: AdvisorRequest) -> AdvisorContext:
    from histrategy.llm.adapter import LLMAdapter
    from histrategy.llm.advisor import StrategicAdvisor
    from histrategy.server.room_manager import _get_room

    try:
        room = _get_room(room_id)
    except Exception as exc:
        raise AdvisorRequestError("Room not found") from exc
    if not room:
        raise AdvisorRequestError("Room not found")
    faction_id = request.faction_id
    # Determine faction — default to first human slot
    fid = faction_id
    if not fid:
        human_slots = list(room.human_slots())
        fid = human_slots[0].faction_id if human_slots else ""

    if not fid:
        raise AdvisorRequestError("No faction found")

    # Get world state and faction info
    ws = room.world_state
    if not ws:
        raise AdvisorRequestError("Failed to load game state")

    faction = ws.factions.get(fid)
    if not faction:
        raise AdvisorRequestError(f"Faction {fid} not found")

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

    unit_counts = Counter()
    for army in (getattr(ws, "armies", {}) or {}).values():
        if army.faction_id == fid and army.total_troops > 0:
            unit_counts.update({getattr(unit, "value", str(unit)): count for unit, count in army.units.items()})

    local_state = {
        "turn": ws.turn_number,
        "year": ws.year,
        "season": getattr(ws.season, "cn", str(ws.season)),
        "faction_id": fid,
        "scenario": getattr(room, "scenario", ""),
        "my": {
            "strength": getattr(faction, "strength_actual", 0),
            "army_composition": ", ".join(f"{unit}: {count}" for unit, count in sorted(unit_counts.items())) or "?",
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

    try:
        llm = LLMAdapter()
    except Exception:
        llm = None
    language = _resolve_advisor_lang(request.lang, room)
    available = bool(llm and llm.is_available)
    if available and hasattr(llm, "set_room_context"):
        llm.set_room_context(room.id, room.quarter_number + 1, room.scenario, lang=language)
    advisor = StrategicAdvisor(llm, language=language, scenario=room.scenario)
    return AdvisorContext(room, fid, local_state, personality, advisor, available)


def advise_json(room_id: str, request: AdvisorRequest) -> dict:
    """Collect the same validated events as SSE into a single JSON response."""
    chunks = []
    result = {}
    with closing(stream_advice(room_id, request)) as events:
        for event in events:
            if isinstance(event, str):
                chunks.append(event)
            elif "error" in event:
                return {"ok": False, "error": event["error"]}
            elif event.get("type") == "strategies":
                result = event
    if request.mode == "council" and not result:
        return {"ok": False, "error": "Council response missing validated proposals"}
    # Keep the legacy multiplayer UI's suggestions field as a presentation alias.
    return {"ok": True, "analysis": "".join(chunks), **result,
            "suggestions": result.get("strategies", [])}


def council_query(language: str, goal: str) -> str:
    """The council schema owns the plan count and format, not this prompt."""
    if language.startswith("en"):
        return (
            "Analyze the strategic situation. Evaluate the options and their risks. "
            "Write all player-facing analysis, titles and decisions in English. "
            "Evaluate the feasibility of the player's goal without inventing targets."
            + (f" Player goal: {goal}" if goal else "")
        )
    return (
        "请用中文分析当前局势及方案风险。"
        "评估主公目标的可行性，切勿编造不存在的目标。"
        + (f" 主公目标：{goal}" if goal else "")
    )


def stream_advice(room_id: str, request: AdvisorRequest):
    """Yield transport-independent advice events, including terminal errors."""
    from histrategy.server.council import generate_proposals
    from histrategy.server.text_stream import buffered_events, buffered_text

    request_id = None
    completed = False
    failure_status = "failed"
    try:
        ctx = prepare_advisor(room_id, request)
        request_id = start_advisor_request(
            ctx.room.id, ctx.faction_id, ctx.room.quarter_number + 1,
            request.mode, ctx.advisor._language, request.goal,
        )
        if not ctx.available:
            raise AdvisorRequestError("LLM not available")
        goal = request.goal.strip()
        if request.mode == "query":
            question = (goal or "Explain the current situation") + (
                "\nAnswer this question only. Do not issue orders or produce selectable strategies. "
                "This conversation cannot change world state."
            )
            chunks = []
            with closing(buffered_text(
                ctx.advisor.advise_player_stream(ctx.local_state, ctx.personality, question)
            )) as answer:
                for text in answer:
                    chunks.append(text)
                    yield text
            finish_advisor_request(request_id, "completed", analysis="".join(chunks))
        else:
            query = council_query(ctx.advisor._language, goal)
            yield from buffered_events(generate_proposals(
                ctx.advisor, ctx.room, ctx.faction_id, ctx.local_state, ctx.personality, query, goal,
                request_id=request_id,
            ))
        completed = True
    except GeneratorExit:
        failure_status = "cancelled"
        raise
    except AdvisorRequestError as exc:
        yield {"error": str(exc)}
    except Exception:
        _log.exception("Council proposal generation failed")
        yield {"error": "Council unavailable or proposal invalid; please ask again"}
    finally:
        if request_id is not None and not completed:
            try:
                finish_advisor_request(request_id, failure_status)
            except Exception:
                _log.exception("Could not finalize advisor request %s", request_id)

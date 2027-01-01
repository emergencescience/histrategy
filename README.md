# Histrategy (三國志略)

**An open-source, AI-powered historical strategy game.**

> *In 207 AD, the Han dynasty crumbles. Warlords vie for control of the realm. You take command — write your own chapter in history. Or re-live the chaos of 44 BC Rome, where Octavian, Antony, and Cleopatra struggle for supremacy.*

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Made by Emergence Science](https://img.shields.io/badge/Made%20by-Emergence%20Science-8A2BE2)](https://emergence.science)

---

## Scenarios

| Scenario | Year | Factions | Language |
|----------|------|----------|----------|
| **Three Kingdoms** | 207 AD | Cao Cao, Liu Bei, Sun Quan | English, 中文 |
| **Rome Triumvirate** | 44 BC | Octavian, Antony, Cleopatra, Senate | English, 中文 |
| **Southern Ming (山河鼎革)** | 1645 AD | Southern Ming, Qing, Peasant Army, Zheng Clan | 中文 |

> 🏠 **《山河鼎革》已停止云端服务** — 自建即可继续游玩（scenario id: `nanming`）。
> 云端（emergence.science）不再接受新房间，但源码完全开放：克隆本仓库后本地运行即可体验全部 4 个势力。安装见下方 Quick Start。

## Quick Start

### Run locally from source

Use **Python 3.11 or later** with its `sqlite3` module. SQLite runs in the Python process, so local play needs neither a database server nor the `sqlite3` command-line tool.

```bash
git clone https://github.com/emergencescience/histrategy.git
cd histrategy
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ./histrategy-engine -e '.[web]'

# Set a provider key to enable LLM-powered gameplay.
export OPENAI_API_KEY="your-key"
export OPENAI_API_MODEL="gpt-4o-mini"
export HISTRATEGY_DATA_DIR="$PWD/.histrategy-data"
python -m uvicorn histrategy.server.api:create_app --factory --host 127.0.0.1 --port 8080
```

Open [the local game room UI](http://127.0.0.1:8080/mp) or [the API docs](http://127.0.0.1:8080/docs). The server stores rooms in `.histrategy-data/histrategy.db` with the command above. Without a model key, you can test the local server with deterministic settlement and fallback chronicles.

- To use an OpenAI-compatible endpoint, set `OPENAI_API_BASE`, `OPENAI_API_KEY`, and `OPENAI_API_MODEL` in the server environment.
- To use a separate NPC endpoint, set `NPC_API_BASE`, `NPC_API_KEY`, and `NPC_API_MODEL` together. A partial override uses the shared endpoint. Set `HISTRATEGY_NPC_THINKING=enabled` or `disabled` to override the NPC thinking setting. V2 NPCs can use the shorter forecast with `HISTRATEGY_NPC_PROMPT_FORMAT=compact`. Advisor and narrator requests continue to use the shared endpoint.
- To enable Southern Ming for self-hosting, set `HISTRATEGY_ALLOW_RETIRED_SCENARIOS=1` before starting the server.
- To use PostgreSQL, install with `'.[web,db]'` in place of `'.[web]'` and set `HISTRATEGY_DATABASE_URL` to the connection URL.
- For local operator analytics, set `HISTRATEGY_PROXY_KEY` in the server environment and send the same value in `X-Histrategy-Proxy-Key` to `/api/operator/histrategy/overview` or `/api/operator/histrategy/rooms/{room_id}`. No local user ID or role is required; never expose this service key in a public browser client.

### Run with Docker Compose

```bash
export OPENAI_API_KEY="your-key"
export OPENAI_API_MODEL="gpt-4o-mini"
docker compose up --build -d
```

Open [the local game room UI](http://localhost:8080/mp). Compose mounts `.histrategy-data/` for SQLite.

## Integration smoke test: Sun Quan's council and chronicle

Before starting the server, load local credentials with `set -a; source .env; set +a`. Use a separate test database to avoid modifying real saves. The following requires curl, jq, and a model supporting streamed JSON Schema responses. Both advisor endpoints accept POST JSON bodies (`faction_id`, `goal`, `lang`). Both return the same validated, persisted council proposals; `/advisor` returns JSON and `/advisor-stream` streams SSE. Both require an available LLM.

```bash
BASE=http://127.0.0.1:8080
ROOM=$(curl -fsS "$BASE/api/single-player/start" \
  -H 'Content-Type: application/json' \
  -d '{"scenario":"three-kingdoms","faction":"wu","lang":"zh"}' | jq -er .game_id)

curl -fsSN "$BASE/api/rooms/$ROOM/advisor-stream" \
  -H 'Content-Type: application/json' \
  -d '{"faction_id":"wu","lang":"zh","goal":"稳固江东，发展农业，暂不主动出兵"}' \
  | tee /tmp/histrategy-advice.sse

PLAN=$(sed -n 's/^data: //p' /tmp/histrategy-advice.sse \
  | jq -Rce 'fromjson? | objects | select(.type=="strategies") | .strategies[0]')
RESULT=$(curl -fsS "$BASE/api/single-player/$ROOM/command" \
  -H 'Content-Type: application/json' \
  -d "$(jq -cn --argjson p "$PLAN" '{decision:$p.command,suggestion_id:$p.suggestion_id,option:"top",lang:"zh"}')")
echo "$RESULT" | jq -e '.ok == true'
TURN=$(echo "$RESULT" | jq -er .turn)
curl -fsSN "$BASE/api/rooms/$ROOM/narrative-live-stream?quarter=$TURN"
```

Verify both streams end with `data: [DONE]`, contain no error frames, and the chronicle describes the settled turn.

## Engines

| Engine | Description | LLM | Best For |
|--------|-------------|-----|----------|
| **V3** (default) | Deterministic baseline + macro-policy LLM simulation | When configured | **Production play** |
| V2 | Deterministic quarterly settlement | No LLM in settlement | Offline, testing, balance tuning |
| ~~V1~~ | ~~Single LLM call per turn simulating the whole world~~ | — | **Removed 2026-10-03** (hallucinated numbers) |

V3 is the default — **no environment variable required**. Set `HISTRATEGY_ENGINE=v2`
only to force the deterministic engine (offline/testing).

## Architecture

```
histrategy/              # Full game: FastAPI server, web UI
histrategy-engine/       # Core engine: WorldState, TurnController, formulas
```

The FastAPI server uses `histrategy-engine` and persists rooms in SQLite or PostgreSQL. External agents can host multiplayer games by calling the HTTP API; no local SDK is required.

## Key Features

- **Persistent games**: Web rooms are stored in SQLite or PostgreSQL and can be resumed through the HTTP API.
- **Multi-scenario**: Three Kingdoms and Rome Triumvirate supported. Extensible design.
- **Bilingual**: English and Chinese are supported by the server and web UI.
- **AI NPCs**: Opposing warlords make their own decisions based on personality and situation.
- **Agent-native**: Designed for Hermes, OpenClaw, and other AI agents to host multiplayer games.

## For AI Agents

An OpenClaw, Feishu, or other chat agent can host a game by starting this HTTP
server, creating a room with the REST API, and forwarding each player
command to `/api/rooms/{room_id}/decide`. Keep the mapping between chat
users and factions in the agent, not in a local SDK.

## Documentation

- [Game Manual](https://emergence.science/en/games/histrategy)
- [Engine Design](https://github.com/emergencescience/histrategy/blob/main/docs/design/)

## License

MIT © [Emergence Science](https://emergence.science)

# Histrategy（三国志略）

**一款由 AI 驱动的开源历史策略游戏。**

## 快速开始

使用 Python 3.11 或更高版本，并确保 Python 自带 `sqlite3` 模块：

```bash
git clone https://github.com/emergencescience/histrategy.git
cd histrategy
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ./histrategy-engine -e '.[web]'

export DEEPSEEK_API_KEY="your-key"
export HISTRATEGY_DATA_DIR="$PWD/.histrategy-data"
python -m uvicorn histrategy.server.api:create_app --factory --host 127.0.0.1 --port 8080
```

打开[本地游戏房间](http://127.0.0.1:8080/mp)或[API 文档](http://127.0.0.1:8080/docs)。房间通过 SQLite 或 PostgreSQL 持久化；不设置模型密钥时，也可以使用确定性结算和离线叙事测试服务器。

- OpenAI 兼容接口：设置 `LLM_API_BASE`、`LLM_API_KEY` 和 `LLM_MODEL`。
- 自建《山河鼎革》：启动前设置 `HISTRATEGY_ALLOW_RETIRED_SCENARIOS=1`。
- PostgreSQL：安装 `'.[web,db]'` 并设置 `HISTRATEGY_DATABASE_URL`。

### 使用 Docker Compose

```bash
export DEEPSEEK_API_KEY="your-key"
docker compose up --build -d
```

打开[本地游戏房间](http://localhost:8080/mp)。Compose 将 SQLite 数据库写到 `.histrategy-data/`。

## 引擎选择

| 引擎 | 说明 | LLM | 适用场景 |
|------|------|-----|----------|
| V2 | 确定性季度结算 | 不需要 | 测试、离线、平衡调校 |
| V3 | 确定性基线 + 宏观政策 LLM 模拟 | 配置密钥后启用 | 默认生产模式 |

**V3 是默认引擎**。想强制使用确定性引擎时，设置 `HISTRATEGY_ENGINE=v2`。

## 架构

```
histrategy/              # FastAPI 服务器、数据库房间和开发者 Web UI
histrategy-engine/       # 核心引擎：WorldState、TurnController、公式
scenarios/               # 剧本初始状态和知识数据
```

所有玩家和 NPC 都通过同一个数据库房间服务提交决策；外部 Agent 通过 REST API 接入，不需要安装本地 SDK。

## 核心特性

- **持久化游戏**：房间存储在 SQLite 或 PostgreSQL 中，可通过 HTTP API 恢复。
- **多剧本**：支持三国、罗马三巨头等剧本。
- **双语**：服务器和 Web UI 支持中文与英文。
- **AI NPC**：对手势力根据性格和局势自主决策。
- **Agent 友好**：OpenClaw、飞书机器人或其他聊天 Agent 可通过 REST API 主持多人游戏。

## 为 AI Agent 接入

Agent 启动 HTTP 服务后，创建多人房间，并把聊天用户与势力的映射保存在 Agent 中。每位玩家提交决策时，将命令转发到：

```text
POST /api/games/{game_id}/command
```

## 可用势力

| 势力 | faction 参数 | 君主 |
|------|-------------|------|
| 曹魏 | `cao` | 曹操 |
| 蜀汉 | `shu` | 刘备 |
| 东吴 | `wu` | 孙权 |

罗马剧本：`octavian`、`antony`、`cleopatra`、`senate`

## 游戏规则

- **回合制**：每回合 = 一个季节。春→夏→秋→冬
- **资源**：兵力、粮草、资金、士气
- **内政**：发展商业、开垦农田、招募乡勇
- **军事**：出征、防守、奇袭、攻城
- **外交**：结盟、离间、劝降、纳贡
- **NPC**：AI 势力自主行动，相互征战

## 文档

- [游戏手册](https://emergence.science/zh/games/histrategy)
- [引擎设计](https://github.com/emergencescience/histrategy/blob/main/docs/design/)

## 许可证

MIT © [Emergence Science](https://emergence.science)

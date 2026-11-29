# 三國志略 (Histrategy)

**开源 AI 驱动的历史策略游戏。**

> *建安十二年，汉室倾颓，群雄逐鹿。你执掌一方诸侯，书写属于你的传奇。亦可重返公元前 44 年的罗马，见证屋大维、安东尼与克利奥帕特拉争夺天下。*

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Made by Emergence Science](https://img.shields.io/badge/Made%20by-Emergence%20Science-8A2BE2)](https://emergence.science)

---

## 剧本

| 剧本 | 年份 | 可选势力 | 语言 |
|------|------|----------|------|
| **三国** | 公元 207 年 | 曹操、刘备、孙权 | 中文, English |
| **罗马三巨头** | 公元前 44 年 | 屋大维、安东尼、克利奥帕特拉、元老院 | 中文, English |

## 快速开始

### 从源码运行

需要 **Python 3.11 或更新版本**，并且可以导入标准库的 `sqlite3`。本地运行时，SQLite 在 Python 进程内工作，无需启动数据库服务，也无需安装 `sqlite3` 命令行。

```bash
git clone https://github.com/emergencescience/histrategy.git
cd histrategy
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ./histrategy-engine -e '.[web]'

# 设置模型服务的密钥以启用 LLM 推演。
export DEEPSEEK_API_KEY="your-key"
export HISTRATEGY_DATA_DIR="$PWD/.histrategy-data"
python -m uvicorn histrategy.server.api:create_app --factory --host 127.0.0.1 --port 8080
```

打开[本地游戏房间](http://127.0.0.1:8080/mp)或 [API 文档](http://127.0.0.1:8080/docs)。按以上命令启动时，房间存档写入 `.histrategy-data/histrategy.db`。没有密钥时，可以用确定性结算和备用战报测试本地服务。

- 如果使用 OpenAI 兼容接口，在服务端环境中设置 `LLM_API_BASE`、`LLM_API_KEY` 和 `LLM_MODEL`。
- 如果自建游玩《山河鼎革》，启动前设置 `HISTRATEGY_ALLOW_RETIRED_SCENARIOS=1`。
- 如果使用 PostgreSQL，把安装命令中的 `'.[web]'` 换成 `'.[web,db]'`，再通过 `HISTRATEGY_DATABASE_URL` 设置连接地址。

### 使用 Docker Compose

```bash
export DEEPSEEK_API_KEY="your-key"
docker compose up --build -d
```

打开[本地游戏房间](http://localhost:8080/mp)。Compose 将 SQLite 数据库和备份写到 `.histrategy-data/`。

### 使用本地 SDK

按源码方式安装主应用和引擎后，在同一个 Python 环境中安装 SDK。

```bash
python -m pip install -e ./histrategy-sdk
```

```python
from histrategy_sdk import Room

room = Room.create("my-game", faction="cao", scenario="three-kingdoms", lang="zh")
result = room.play("整顿内政，发展农业，储备粮草。")
print(result["narrative"])
```

## 引擎选择

| 引擎 | 说明 | LLM | 适用场景 |
|------|------|-----|----------|
| **V1**（已下线） | ~~每回合单次 LLM 调用推演全世界~~ | — | **2026-10-03 移除**（数值幻觉） |
| V2 | 确定性结算（V3 的基线） | 结算阶段不调用 LLM | 测试、离线、平衡调校 |
| V3 | 混合：确定性基线 + LLM 非线性层 | 配置密钥后启用 | 高级模拟 |

**V3 是默认引擎，无需设置任何环境变量**。只有想强制走确定性引擎（离线/测试）时才设 `HISTRATEGY_ENGINE=v2`。

## 架构

```
histrategy/              # 完整游戏：FastAPI 服务器、Web UI
histrategy-sdk/          # 玩家 SDK：Room、DirectEngine（文件存储）
histrategy-agent/        # Agent 集成：TurnProcessor、IM 适配器
histrategy-engine/       # 核心引擎：WorldState、TurnController、公式
```

主应用和 Agent 复用 `histrategy-engine`。SDK 在 Python 进程内运行游戏时也会用到主应用。

## 核心特性

- **持久化游戏**：Web 房间使用数据库存档。本地 SDK 使用文件存档，可通过 `Room.load(名称)` 恢复。
- **多剧本**：三国和罗马三巨头已支持。可扩展设计。
- **双语**：SDK 级别支持中英文。传入 `lang="zh"` 或 `lang="en"`。
- **AI NPC**：对手势力根据性格和局势自主决策。
- **Agent 原生**：专为 Hermes、OpenClaw 等 AI Agent 设计，可在任意聊天平台主持多人游戏。

## 为 AI Agent 安装

让你的 Agent 在聊天中主持策略游戏：

```bash
# OpenClaw
cp histrategy-agent/skills/openclaw/SKILL.md ~/.openclaw/skills/histrategy.md

# Hermes Agent
hermes skills install https://raw.githubusercontent.com/emergencescience/histrategy/main/histrategy-agent/skills/hermes/SKILL.md
```

## 可用势力

| 势力 | faction 参数 | 君主 |
|------|-------------|------|
| 曹魏 | `cao` | 曹操 🔵 |
| 蜀汉 | `shu` | 刘备 🟢 |
| 东吴 | `wu` | 孙权 🔴 |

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
- [SDK 参考](https://github.com/emergencescience/histrategy/blob/main/histrategy-sdk/README.md)
- [引擎设计](https://github.com/emergencescience/histrategy/blob/main/docs/design/)

## 许可证

MIT © [Emergence Science](https://emergence.science)

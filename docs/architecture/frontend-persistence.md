# Histrategy Frontend + Persistence Architecture

## 当前架构

`histrategy/web/` 是开发者本地调试用的静态 HTML/CSS/JS 前端。它由 FastAPI 直接提供，前端通过同源 REST API 与房间服务通信；本次清理不修改该目录。

```text
┌──────────────────────────────────────────────┐
│ histrategy/server/api.py (FastAPI :8080)    │
│  /, /mp, /css/*, /js/*, /images/*           │
└──────────────────────┬───────────────────────┘
                     HTTP/REST
┌────────────────────▼─────────────────────────┐
│ room_manager → GameRoom → QuarterlyResolver │
│  EngineServices 只构造结算所需服务组件        │
└────────────────────┬─────────────────────────┘
                     │
       ┌─────────────▼─────────────┐
       │ SQLite 或 PostgreSQL       │
       │ room/world state/turn log  │
       └────────────────────────────┘
```

所有势力，包括人类玩家和 NPC，都在同一个 `GameRoom` 中提交决策。V2 使用确定性季度结算；V3 在同一季度结算流程中使用 `_macro_sim` 进行宏观政策模拟。旧的 `GameEngine`、文件式 JSON 备份、单机 SDK 和 Agent 直连层不再是运行时路径。

## 持久化

- 本地开发默认使用 SQLite，数据目录由 `HISTRATEGY_DATA_DIR` 控制。
- 部署环境可以设置 `HISTRATEGY_DATABASE_URL` 使用 PostgreSQL。
- 房间状态由数据库的 `load_room` / `save_room` 读写；不再写入仅供备份、无法自动恢复的 JSON 快照。
- 外部 Agent（例如 OpenClaw 或飞书机器人）通过 HTTP API 创建房间和提交命令，不需要安装 Python SDK，也不需要共享进程内状态。

## 前端交互流程

```text
用户打开 /mp
  ↓
前端 POST /api/games 创建房间
  ↓
前端 POST /api/games/{game_id}/command 提交势力决策
  ↓
room_manager 收集所有势力决策
  ↓
QuarterlyResolver 结算并保存 world state 与 turn result
  ↓
前端 GET 房间状态 / 订阅 SSE，渲染叙事和世界状态
```

## 维护边界

`histrategy/web/` 仅包含开发者 UI 资源，不承担持久化和游戏规则。后端 API、房间编排、引擎组件和数据库适配器可以独立演进；修改 API 契约时，应同步更新前端调用和服务端测试。

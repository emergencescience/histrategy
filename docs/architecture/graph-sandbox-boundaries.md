# graph-sandbox：领域边界、解析与季度 workflow

## 决策

保留两个 Python 包的职责分工，不为了目录统一而合并它们：

- `histrategy-engine/src/histrategy_engine` 是可独立安装的领域包：世界类型、规则计算、行动约束、事件效果；不依赖 FastAPI、房间、SQL、LLM 或 Portal。
- `histrategy/engine` 是应用编排：收集命令、选取参与者、调用领域机制、调用模型适配器、持久化及安排叙事。
- `scenarios/*` 是场景资产：规则参数、提示词、知识和初值。
- `graph-sandbox` 将承载有证据的状态查询和受限判断契约；先迁移已验证的小机制，不复制整套 Python 结算器。HTTP 是适配器，不是领域逻辑的前提。

## 第一轮实现（后续迁移见季度经济文档）

### 征兵边界

领域包新增 `military/recruitment.py`：

- `RecruitmentAction` 校验输入；`RecruitmentRules` 校验配置；`plan_recruitment` 无副作用计算效果。
- `apply_recruitment_commands` 应用已校验的效果；没有 NPC/玩家或 LLM 概念。
- 同一批次多条 recruit/conscript/disband 共享各自季度预算，不能重复下令绕过上限。
- 采用原辅助函数的常备军上限（人口 15%），保留现有募兵 3%、征召 2%、裁军 15%、驻军最低 500 和最小行动 50；它们现由场景规则加载。应用这些上限会改变此前绕过辅助函数的内联路径行为。
- 裁军先减少预备兵，再精确减少已部署单位；按最大余数法分配整数人数，避免截断误差导致军队与总兵力不一致。
- 本次明确 faction.population 为含在籍军人的总人口，征募／复员均不增加或减少它，防止原先“募兵不减人口、裁军却加人口”的人口增殖。原来的玩家领地募兵仍走 territory.population 的旧机制，属于下一阶段统一范围，不能视为所有人口口径已统一。
- 保留零士气，不再用 `or 50` 把它恢复到 50。
- 非法结构／数量不执行，不阻塞后续合法命令；部署军队多于总兵力时拒绝裁军，不应用一半效果。

`_apply_npc_structured_recruitment` 只筛选 NPC、转换 typed/dict 命令、调用领域入口、记录事件，返回受影响势力数。`QuarterlyResolver.resolve` 中的内联副本已经删除。确定性 baseline 不再同时执行 NPC 征兵，避免双重记账。原有玩家领地级募兵机制没有在这次跨粒度重写。

### 经济规则单一来源

将引擎内置 `rules/economy.yaml` 的公式和常量合并到 `scenarios/three-kingdoms/rules/economy.yaml`，删除旧文件；保留旧场景参数组与注释以免无意更改场景资产语义。

- `EngineServices` 把 scenario-aware `RuleInterpreter` 注入 `DomesticEngine`。
- 其他场景继承三国参考经济机制，可在自身 `economy.yaml` 递归覆盖。罗马目前没有独立 economy 文件，使用参考机制。
- 不把 military.yaml 混入经济平面：其中也有 `recruitment` 根键，但属于不同 schema。测试覆盖这个真实冲突。
- `HISTRATEGY_SCENARIOS_DIR` 可指定外部场景根目录；缺失必要规则时报错。
- 显式 `RuleInterpreter(rules_dir=...)` 保持隔离目录模式，便于自定义场景与测试。
- 构建 wheel/sdist 时从 canonical 文件生成资源副本，不恢复第二份可编辑源码。已经验证从源码包构建 wheel，以及离开仓库目录后加载三种场景规则。

这不是所有经济参数均已统一：应用层 `QuarterlyEngine.EconomyParams` 仍参与财政／饥荒惩罚。后续应将其独立命名的配置迁入同一场景规则包，先用同题回放保持行为，再消除重复模型。不要把旧 `food.*` 字段误认为当前 `food_production.constants.*` 的别名。

### 在线语义解析与 council

本次发现 `_parse_single_segment` 是 IntentParser 的关键词分支；v3 主链路其实使用 PolicyParser，council 选项预览和部分缓存路径又使用 IntentParser。只重写一个函数不能解决两套命令语义不一致。

已修正：

- 在线模型的空结果不再触发关键词补命令；模型故障也不回退到猜测执行。
- IntentParser 不再因返回空数组而要求模型“必须产出至少一条命令”。
- PolicyParser 优先使用 JSON object 结构化结果，包含 commands 数组，保留旧适配器的文本解析兼容；注入场景与当前状态 ID。
- v3 PolicyParser 使用配置的意图模型（HISTRATEGY_INTENT_MODEL），不再无条件使用宏观叙事模型。
- 关键词解析保留为离线兼容能力，不继续作为在线自由文本扩展机制。

尚未做到：两种 Command 的统一 schema、provider 原生 strict JSON Schema、clarify/proposal/wait 等显式结果状态、完整真实玩家留出集和线上成功率验证。返回空命令只表示未接受任何命令，现有季度流程仍可能继续 NPC 回合；完整的澄清与确认闸门需要明确区分“主动等待”和“解析失败”，不能把这个修复当成完整 UI 流程已完成。

建议目标协议：

```json
{
  "status": "execute | proposal | clarify | wait",
  "commands": [],
  "assumptions": [],
  "question": "",
  "state_version": 1
}
```

这是协议草案，尚未实现。流程应为：自由文本 + 状态候选 → 快速 LLM 结构化提案 → 参数／实体／权限校验 → 有歧义时澄清 → 玩家确认 → 结算。开放式组合动作、数量与条件提取优先使用支持结构化输出的快速 LLM；Jev 适合候选已知的路由、是否满足条件或证据相关性判断，不让它猜世界事实。用中文真实玩家同题测试决定模型，不以“flash”或模型品牌代替质量证据。

council 应在提出方案时解释假设；点击确认后提交结构化方案，避免“生成建议 → 转回文字 → 再用另一套 parser 猜一次”。建议把已确认计划绑定 state version，过期必须重新验证。当前 parsed_commands SSE 与提交契约尚需下一阶段统一。

### advisor 场景缺失

旧 `prompt_loader` 固定从 three-kingdoms 读取 advisor，StrategicAdvisor 没有 scenario 参数；南明和罗马即使缺文件仍使用三国目录中的通用提示词。这是场景路由缺陷，而不只是缺两个文件。

已添加南明、罗马的中英文 advisor 提示词；StrategicAdvisor 与 API 显式传 scenario；advisor 选项预览与预计算也传递 scenario。英文不会静默退回中文或三国版本。

`_advisor_first_enabled` 对“玩家决策解析”第四块的灰度开关仍保留原范围；这是已有 rollout 策略，不等于所有场景已启用同一 council 产品流程。

## 后续重构顺序

1. 统一剩余玩家／NPC 征兵语义，区分 faction 总人口和 territory 平民人口；保留明确定义的单位类型机制。
2. 将应用层季度经济计算移入领域组件，用同一场景包注入强类型参数；为每个参数登记消费者和对照回放。
3. 统一 IntentParser / PolicyParser / advisor 确认计划的输出契约和错误状态，停止再解析已确认文本。
4. 将季度流程拆成小步骤，最后再决定是否需要持久化 workflow 框架。
5. graph-sandbox 先旁路比较一类机制；Python/Node 中只保留一个权威应用结果的位置。

## QuarterlyResolver 的 workflow 设计

它适合 workflow，但 workflow 不等于必须引入 LangGraph。建议先采用明确的 Python 步骤与 context：

```text
collect_and_validate_decisions
  → snapshot_inputs
  → deterministic_domain_resolution
  → bounded_model_proposals
  → validate_and_plan_effects
  → atomic_commit
  → render_committed_narrative
```

步骤应返回 typed 结果和事件；资源状态只经统一 effect applier 修改。提交前失败不能留下半轮状态；提交后叙事失败可以从同一回执重试。命令 ID、状态版本、规则版本和持久化模型回包支持去重与重放。禁止 baseline 失败后静默继续生成成功战报。

当前 resolve 在抽出征兵后 Radon CC 从 109 降到 75；仍不是完整事务式 workflow，上述时钟、快照和提交改造需要单独回归，不适合一次性重排全部步骤。

## 前端边界建议

没有创建新 GitHub 仓库，没有迁移前端，没有添加同步脚本。当前前端仍在 surprisal-portal。

- 单人维护阶段优先组件包／独立源码边界，不立即引入运行时 Module Federation。
- 如果需要独立仓库，建议名 `histrategy-web`，同时提供本地预览与可嵌入组件；Portal 只负责路由、账户和外壳。
- 优先版本化包依赖。若采用 .mjs 同步，使用显式文件清单、提交版本／hash、check 模式及生成目录；不要通过字符串替换改写业务逻辑。只允许源仓库到 Portal 单向同步。
- Vercel Microfrontends / Next.js 多区路由适合独立部署时按路径挂载；它不会自动共享 React 状态、Portal 布局或登录集成，需明确 assets、API 和会话边界。现有流量与团队规模暂不要求额外部署。

## 验证

新增 44 个回归案例。修改后全量命令：

```sh
PYTHONPATH=.:histrategy-engine/src .venv/bin/python -m pytest \
  tests histrategy-engine/tests --import-mode=importlib -m 'not llm_e2e' -q --tb=short
```

当前 542 passed、19 failed、16 errors；独立解压 HEAD 的未修改源码用相同命令为 498 passed、同样 19 failed、16 errors，失败／错误节点集合一致。已有失败包括旧 orchestrator 集成、移除的 RAG fixture 和旧数值断言，本次没有通过删除或放宽这些测试掩盖问题。

本次涉及文件 Ruff 检查通过；engine 源码包与 wheel 构建通过；wheel 在仓库外加载三种场景规则通过。没有调用真实模型，没有测得玩家解析率提升，没有部署生产。

## 第二轮更新

季度经济、惩罚和 EconomyParams 已迁入领域包，玩家领地级募兵也已迁移效果应用。第一轮中关于“尚未迁移”的描述是当时的边界记录。当前实现、行为修正、验证和前端开发方案见 [季度经济迁移](quarterly-economy-migration.md)。

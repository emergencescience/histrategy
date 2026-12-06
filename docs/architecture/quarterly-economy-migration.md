# 季度经济、惩罚与领地募兵迁移

## 当前职责

`histrategy_engine.economy` 负责季度经济参数、计算、显式效果和财政／粮食惩罚。`histrategy/engine/quarterly_engine.py` 只保留兼容导出；应用层 services/resolver 已直接依赖领域包。

EconomyParams 在本轮立即迁移，不再等待 graph-sandbox。只读参数从 `scenarios/three-kingdoms/rules/economy.yaml` 的 `quarterly_economy` 节点加载。罗马在自己的 economy.yaml 覆盖季节系数，南明继承参考值；缺失、未知、非有限和越界字段拒绝加载。原来的 `EconomyParams(**overrides)` 测试／实验入口仍可用；场景不再写死在 Python 的季节映射表中。参数对象现在不可变，需要新建参数实例而不是原地调参。

`treasury_penalties` 与 `territory_recruitment` 也使用同一场景规则加载链路。DomesticEngine 和 QuarterlyEngine 仍是不同粒度的机制，不把它们数值不同的参数强行当作同一含义。

## 季度计算边界

- `plan_quarter` 在私有快照上计算，输出 QuarterPlan（结果、效果、原状态和征召历史前置条件），不修改真实世界或引擎征召历史。
- `commit_quarter` 先检查完整快照及历史是否过期，再预检全部效果，最后应用状态和征召历史。
- `execute_quarter` 是兼容的“计划后立即应用”入口。
- 无效税率、征兵量或资源不会先修改一部分真实状态。
- 开发度变化此前只写进报告而未应用，现在与结果一致地应用；法令加税和征召减产也同步到最终报告／库存，避免局部变量与结果字典分叉。
- 这是一道内存计算边界，不替代外层数据库事务、持久化命令幂等或世界版本号。QuarterPlan 是可信进程内对象，不是让客户端提交的授权凭证。
- 非 settled_faction_ids 的布景势力不参与季度经济与惩罚。

## 惩罚修正

`plan_penalties` 是纯计算，`apply_treasury_penalties` 先检查所有参与势力及其单位计划，再应用效果。

旧逻辑多个分支反复从季初 strength/morale 赋值，饥荒可能覆盖财政减员、最后溃散又覆盖前面的变化。新逻辑在剩余人数上组合损失，累计士气影响；破产或饥荒不再额外叠加溃散分支。原本已亏空的阵营不会因另一个分支重新获得士兵。

军转民不再增加已经包含在籍军人的阵营总人口。单位数超出权威 faction strength 的旧档，单独报告为单位台账校正，不把这部分算作本季伤亡；随后精确分配实际减员，避免后续 max(deployed,reserve) 把损失恢复回来。裁军、逃兵与粮食损失保持明确标签。

## 玩家领地级募兵

新增 `MilitaryEngine.apply_territory_recruitment`，由领域层执行权限、兵种资源、财政、人口与额度检查，更新军队、国库、人口和兵力。TurnController 只调用它并记录花费。

保留兵种费用及马匹／铁矿／水域前提；领地级限额默认 5%，由场景配置。它和阵营层抽象征募有不同粒度，不以“玩家／NPC”决定价格。人口仍按该领地旧机制表示可用平民；阵营总人口不会在这一步额外变化，后续统一人口模型时仍需明确领地人口与军人驻地的重建口径。

关键修复：底层限流后，上层不再用原始请求人数扣人口、加军队。所有变化使用批准的 result.amount。TurnController 在每次 execute_turn 开始重置额度，多条同领地命令共享本季预算。请求超过实际人口直接拒绝；无资金／无资源／越权不会创建空军队或留下部分扣款。

## council 全量策略

用户确认罗马已 100% 采用 council 三选项交互，这一产品事实成立。

代码边界分别是：

- 后端 `_advisor_first_enabled` 已对白名单中的罗马和三国索要“玩家决策解析”块。
- Portal 页面的 `advisorFirst` 只对罗马隐藏直接发送按钮；三国仍允许绕过 council。
- 当前卡片点击主要提交策令文本和 option／suggestion ID，预览结构化命令尚未成为唯一、可版本校验的后端执行契约。

建议三国最终也 100% 采用“自由表达目标 → council 提案 → 点击确认”，保留用户策略，不限制只能选上／下策。上线前需对齐：预览即执行的计划内容、状态过期重验、模型失败不消耗回合、明确等待操作，以及后端校验防止直接 API 绕过。仅修改后端 `_advisor_first_enabled` 不会隐藏前端按钮，也不能实现强制确认。

本次没有更改前端开关，也没有声称部署了全量策略。当前低流量可先用确定性回归和本地端到端验证，再一次性切换并保留回滚；无需依赖长期百分比分流获得统计显著性。

## 独立前端的目标

认可拆分的主要理由是本地开发成本，而不是运行时规模。目标是：

```text
本地：histrategy-web dev server → 本地 FastAPI → 本地 SQLite／可注入模型
生产：Portal 外壳／账户 → Orchestrator → Histrategy
```

建议建立独立前端开发入口（可以先放同仓库 web/，也可以独立 `histrategy-web` 仓库）。它导出游戏 UI 和可注入的 HistrategyClient；本地适配器直连 API，不导入 Portal 的 getCookie、登录跳转、JWT 或路由 hook；生产适配器才接入 Portal／Orchestrator 的身份与路径。

本地 dev proxy 处理同源 API/SSE，不需要 SMS、email 或 LinkedIn 登录；多数 UI 测试使用 fixture transport，少量端到端测试用 SQLite＋本地模型 stub。仍保留少量覆盖生产网关与真实身份边界的集成测试。拆源码本身不会自动消除认证依赖，必须连同 transport 和 shell 依赖一起抽出；不能以全局关闭生产鉴权代替本地适配器。

前端暂未迁移，也未创建新仓库或同步脚本。若后续选择脚本同步，单向导入组件、类型和样式，版本锁定并检查漂移，不改写业务代码。暂不需要 Module Federation 或增加独立运行时服务。

## 验证

- 新增 27 个领域与领地募兵回归案例，包含纯计划、过期拒绝、错误无部分提交、规则覆盖、军队整数守恒、预算复用和多分支惩罚。
- 全量：570 passed、18 failed、16 errors；上轮已验证基线 542 passed、19 failed、16 errors。本轮无新增失败／错误，修复既有 TestRecruit.test_recruit_insufficient_population。
- 涉及新增领域模块与应用改动的 Ruff 检查通过。TurnController 仍有原有 lint 提示，本轮没有为格式重写整个文件。
- 从源码包构建 wheel，并在仓库外加载三种场景参数和领地征兵配置通过。
- 未部署线上，未更改 Portal 登录和 council 全量开关。

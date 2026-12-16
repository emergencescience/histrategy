# 208 年三国开局的结算校准与工作量

[历史基准、数值出处与计量口径](208-three-kingdoms-historical-baselines.md)

## 当前剧本和无指令回放

本地 histrategy 提交 `bc99ac2` 上，`ScenarioLoader` 为 208 年春加载 **42 个领地节点**。`knowledge/initial_state.json` 只覆盖其中 20 个节点，其余仍取 `knowledge/territories.json`。人口需逐节点改，并检查势力人口和领地求和是否相符。刘表、刘璋保有领地和库存，当前 `settled_faction_ids` 只有曹操、刘备、孙权。

| 势力 | 节点 | 人口 | 名义兵力 | 国库（现行抽象单位） | 粮草（现行抽象单位） |
| --- | ---: | ---: | ---: | ---: | ---: |
| 曹操 | 20 | 1,165,000 | 150,000 | 50,000 | 30,000 |
| 刘备 | 2 | 100,000 | 10,000 | 5,000 | 3,500 |
| 孙权 | 9 | 410,000 | 50,000 | 15,000 | 10,000 |
| 刘表 | 7 | 300,000 | 60,000 | 10,000 | 8,000 |
| 刘璋 | 4 | 235,000 | 50,000 | 12,000 | 15,000 |
| 合计 | 42 | 2,210,000 | 320,000 | 92,000 | 66,500 |

这 221 万人对应游戏地图，和全国估计相比需要先统一地域覆盖。结算回放走 V3 房间调用的确定性基线 `TurnController.execute_turn` 和后继的财政粮荒惩罚，不含玩家或 NPC 指令、历史事件、LLM 宏观层及叙事。人口变化取领地总和；独立基线运行时，势力对象的人口字段可能尚未跑到房间同步步骤。

| 势力 | 春季入仓 | 春季需求 | 春末库存 | 四季未满足量 | 冬末库存 | 全年领地人口变化 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 曹操 | 8,092 | 19,150 | 18,942 | 0 | 20,474 | +76,213（+6.54%） |
| 刘备 | 341 | 1,500 | 2,341 | 0 | 1,546 | +5,711（+5.71%） |
| 孙权 | 2,119 | 6,593 | 5,526 | 0 | 5,193 | +27,684（+6.75%） |

四季都无缺粮，但冬末库存均低于开局，且无事件人口增长明显，单季安全和跨年平衡需要分别验收。压力试验把所有领地和势力的人口乘 10，沿用兵力、库存和系数，三个可玩势力春末库存全部归零：

| 势力 | 春季产出 | 春季需求 | 春季未满足量 | 春季领地人口变化 |
| --- | ---: | ---: | ---: | ---: |
| 曹操 | 81,002 | 124,000 | 12,998 | −36,625 |
| 刘备 | 3,413 | 10,500 | 3,587 | −10,248 |
| 孙权 | 21,226 | 43,493 | 12,267 | −34,686 |

`10×` 是敏感性试验。V3 的领地收成走 `DomesticEngine.calculate_food_production`，当前直接读取代码中的人均产粮常数 0.010 和季节、气候等修正。调整 `rules/economy.yaml` 的 `food_production` 不会改变这条运行路径。`food_consumption` 仍由规则求值，人口损失按仓粮结算后的口粮缺口计算。`quarterly_economy` 有独立参数，不能靠调整那一段解决这条基线的问题。当前税收入账随人口线性放大，例如曹操春税从 23,300 变成 233,000，物价与固定金额阈值也需校准。

从 `apps/histrategy` 目录，用项目 Python 可复现：

```python
import random

from histrategy.engine.scenario_loader import ScenarioLoader
from histrategy.engine.services import EngineServices
from histrategy_engine.economy import QuarterlyEngine

for scale, turns in ((1, 4), (10, 1)):
    random.seed(0)
    world = ScenarioLoader().build_world_state("shu")
    services = EngineServices()
    services.map_engine.load_territories(world.territories)
    for territory in world.territories.values():
        territory.population *= scale
    for faction in world.factions.values():
        faction.population *= scale

    for _ in range(turns):
        season = world.season.name
        opening = {tid: t.population for tid, t in world.territories.items()}
        result = services.turn_controller.execute_turn(
            world, [], year=world.year, turn_number=world.turn_number
        )
        QuarterlyEngine(scenario=world.scenario).execute_treasury_penalties(
            world, result, apply_to_player=True
        )
        for fid in world.settled_faction_ids:
            faction = world.factions[fid]
            change = sum(world.territories[tid].population - opening[tid]
                         for tid in faction.territories)
            print(scale, season, fid, result.resource_changes[fid], faction.food, change)
```

## 可计算的开局样例

以下是一块 **10 万人**的示例领地，用来验算量纲和初始值。所有数值是暂定的设计输入，需按历史重建结果适配到各节点。

- 领地含 1 万常住士兵。民粮每人季 55 kg、军粮每兵季 80 kg，共需 **5,750 吨/季**。民间和官仓尚共用粮池的首版，可以把它称为“可用粮储”。实现官仓、民仓分账时，军粮取官仓、民粮取民间供应与明确的赈济，征粮只是两账之间转移。
- 2.5 万公顷收获面积 × 1.2 吨/公顷 = **3 万吨毛产量**。扣 18% 种粮与损耗，净可用粮 **24,600 吨/年**。暂用春、夏、秋、冬 10%、30%、55%、5% 作为混合作物样例。

| 季度 | 新增可用粮（吨） | 口粮需求（吨） | 季末库存（吨） |
| --- | ---: | ---: | ---: |
| 春 | 2,460 | 5,750 | 2,710 |
| 夏 | 7,380 | 5,750 | 4,340 |
| 秋 | 13,530 | 5,750 | 12,120 |
| 冬 | 1,230 | 5,750 | 7,600 |

期初 6,000 吨，年末多 1,600 吨。确定初始库存时，用各季 `产出 − 需求` 的累计最低值计算必需库存，再加安全存量。此例最低需求期初库存是 3,290 吨。再用歉收、征兵、围城和粮道中断测是否产生与短缺相称的影响。

国库以同样方式从可实现的非粮赋税、折纳与采购、军饷和固定支出反推，然后统一按剧本基期价格记为公斤金当量。假如第一季收入为 7 公斤金当量，支出为 10 公斤，预计季末须留 10 公斤，则期初设 13 公斤金当量。已入仓的实物税只记一次，卖出时才进入可支用国库。样例金额只用于验算，具体国库要依据各方支出与安全边际设定。

## 实施工期与验收

| 工作 | 人日 |
| --- | ---: |
| 固定 208 年春的截点，校订 42 节点郡县、归属和腹地份额，以低中高方案重建人口与动员兵力 | 4–6 |
| 用作物、面积、单产、播收历和粮秣支出建四季账，推期初粮储与国库 | 2–3 |
| 写入剧本，逐项校准 V3 的粮耗、征募、贸易和财政阈值，统一客户端、提示词、API 和存档单位，加入玩家可见的史料与估算说明 | 3–5 |
| 回放及迭代，验证三方开局、四季与跨年、财政和人口、NPC 常规动作、冲击与旧房间兼容 | 2–3 |
| **合计** | **11–17 人日** |

估算以现有引擎和现有粮池上线为范围，约一人两到三周半。完整的官民分仓、独立马料和可追踪迁徙若一并上线，预计另加 **5–8 人日**。已有房间如继续使用旧数值，单位版本须随状态保存；新剧本生效时检查旧存档、单位阈值、历史事件的绝对数值及其他剧本。

验收先测无指令，再测默认 NPC 决策。无灾、无战争的所有可玩势力至少走 8 季，首季不触发缺粮或财政崩溃，跨冬可用储粮非负，正常年人口增长可先用 0–1% 作为调参目标。四季累计库存要能解释，春季净产出低于消耗可由上年结转覆盖。歉收、断粮或非正常征发应能引发真实短缺，人口下降与口粮缺口相称，玩家战报能说明原因。交付时用同一结算结果核对地图人口汇总、军队、库存和 UI 单位。

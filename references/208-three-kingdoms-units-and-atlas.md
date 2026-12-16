# 208 年三国图册、计量单位和开放数据

[历史基准](208-three-kingdoms-historical-baselines.md) · [现行结算与工期](208-three-kingdoms-calibration.md)

## 推荐的产品口径

| 指标 | 引擎与前端口径 |
| --- | --- |
| 粮草 | 势力库存以整数吨结算。先汇总当季的区域产出、损耗和消耗，再统一转成整数吨。若小额交易或耗粮能在同一季反复发生，合并入账或跨季保留不足一吨的尾数。 |
| 人口 | 引擎以整数人结算。中文主界面用万人，英文用 thousand，例如 1,165,000 人显示为 116.5 万人或 1,165 thousand。详情提供整数人数，史料页提供低、中、高估计及口径。 |
| 国库 | 玩家统一看「国库（公斤金当量）」。引擎以固定精度存账，例如用整数克金当量；可支用财力按公开的剧本基期价格标定。实物粮另以吨记账，本地买卖按当季价格扣款并过账。 |
| 作物收成 | 实物吨／季或吨／年。游戏、图册和开局校准均省去 GDP。 |

## 黄金的分量、存量和购买力

汉代金锭通常按斤称量，研究采用约 244 克/斤，出土金锭成色多在 97–99%。黄金用于储值、赏赐和部分大额交易。东汉时其地位下降，部分用途由银和纺织品承担。汉律所见郡级金价还可能按年重定，故不宜用一个汉代固定金价来倒推 208 年各地财库。[〈Tools of Economic Activity in Early Imperial China〉，p. 553](https://pdfs.semanticscholar.org/1733/aec6bbc3e47e54dcab3bbf55b233b16814bb.pdf#page=23)

王莽库存的一条传统说法是 60 万斤，按每斤 0.25 公斤约 150 吨。Scheidel 强调这类数值的史料不确定性，且金可能是记账。现代世界黄金协会估计 2026 年第三季度末全球地上存量 224,200 吨，含珠宝、央行储备、金条等。一个政权的早期传世库存数字和全球资产存量各有统计边界。208 年各势力的实物存量、市场投放量和交易量均缺可靠估值。[Scheidel, *The Monetary Systems of the Han and Roman Empires*](https://www.academia.edu/19124171/The_Monetary_Systems_of_the_Han_and_Roman_Empires) · [World Gold Council, *How Much Gold Has Been Mined?*](https://www.gold.org/goldhub/data/how-much-gold)

| 示例 | 每公斤金约合谷物 | 输入与限制 |
| --- | ---: | --- |
| 早期汉代名义尺度演算 | 6 吨粟 | 以约公元 3 年文献中的 10,000 钱/斤名义比价、现代研究汇总里用于 2 年总产出的 100 钱/石假设、244 克/金斤和本剧本 15 kg/容量石演算。四项相除相乘所得，缺少同地同年成交价。[Scheidel](https://www.academia.edu/19124171/The_Monetary_Systems_of_the_Han_and_Roman_Empires) · [Alfani et al.，补充方法 §2.2](https://api.repository.cam.ac.uk/server/api/core/bitstreams/a658a656-0cd7-451e-ac43-f6654719ee49/content#page=23) |
| 1900 年，美国 | 29 吨小麦 | 法定金价 20.67 美元/金衡盎司，取农场小麦价约 0.62 美元/蒲式耳，按 60 磅/蒲式耳折算。[美联储历史](https://www.federalreservehistory.org/essays/gold-reserve-act) · [NBER 历史农价表](https://www.nber.org/system/files/chapters/c4604/c4604.pdf#page=11) |
| 2024 年，国际商品基准 | 286 吨美国硬红冬麦 | 世界银行当年商品均价 2,388 美元/金衡盎司和 268.7 美元/吨。[World Bank Pink Sheet，2024 全年均价](https://thedocs.worldbank.org/en/doc/18675f1d1639c7a34d463f59263ba0a2-0050012025/related/CMO-Pink-Sheet-May-2025.pdf) |

现代这组麦价比值大约是 1900 年美国示例的 10 倍。古代示例使用另一种谷物并混合名义锚点，不能据此得出 208 年黄金的购买力倍数。战乱、运输、谷物品种和计价渠道都会改变比值。

## 先完成州级重建

暂未找到可直接导入的 **208 年春、同一疆界、同时含常住人口、区域 GDP 和粮食收成**的开放数据。以下来源适合拼接和交叉核对：

| 项目 | 能复用的部分 |
| --- | --- |
| [《后汉书·郡国志》卷 113](https://zh.wikisource.org/zh-hant/後漢書_(維基文庫點校本)/卷113)及相邻卷 | 140 年前后的分郡编户、郡国隶属。先按统一的 208 年春展示分区聚合，再做战乱与迁徙的区间修正。 |
| [CHGIS V6 时间序列](https://chgis.fas.harvard.edu/data/chgis/v6/) | 政区名、行政层级变动、地点参考。官网列学术使用并限制商业使用和再分发。公开页面上线前须核实实际选用文件的许可与再分发条件。 |
| [兵国志汉末三国图册](https://swordandstate.com/zh-hans/history-atlas/three-kingdoms/) | 180–306 年的概略控制分区、事件和史料入口，适合验证荆州等分据。项目提供地图 JSON，网站列出 MIT 源码及 CC BY-SA 4.0 史料汇编，采用地图资产时逐项查归属和上游署名。 |
| [HYDE 3.3](https://github.com/UtrechtUniversity/Hyde-Platform/blob/master/backend/README-HYDE-MODEL-v3.3.txt) | 历史人口、耕地的网格模型，可用于数量级检查和敏感性分析，网格细节来自模型分配。 |
| [翟润卓与高原的长期 GDP 工作论文](https://ssrn.com/abstract=5750762) · [Maddison Project 2023](https://www.rug.nl/ggdc/historicaldevelopment/maddison/releases/maddison-project-database-2023) | 全国和跨期比较。前者构建十年频率的长序列。用于区域 GDP 前，仍需自建按州的人口、耕地和非农产出假设。本次未核验工作论文的底表下载及再分发条件。 |

展示层按约十四个州级分区起步。《历代疆域表》将 194 年析雍州记为十四州，140 年史料的分区口径不同。数据库需列出开局版本实际采用的州部、司隶和雍凉对照。荆州、扬州、关中及其他开局由多方分控的区域，按关键郡或节点单独估计势力份额。其余地区先做州级范围，保留地图外余额。州、节点、势力三种汇总使用独立 ID 和同一归属截点。[《历代疆域表》东汉卷](https://upload.wikimedia.org/wikipedia/commons/8/80/NLC403-312001041467-15798_%E6%AD%B7%E4%BB%A3%E7%96%86%E5%9F%9F%E8%A1%A8_%E5%8D%B7%E4%BA%8C.pdf#page=2)

## 公开页面

前端图册路由为 `/histrategy/three-kingdoms-208`，和游戏入口互相链接。使用约十四个分区的二维示意图，标清「208 年春」，保留江河、要地和可展开的古今地名对照。人口总量用圆大小或州级清单，密度用分区着色，控制争议或边界不确定用斜线。人口、实物收成和军用地理可切换，使用各自的图例和单位。各州详情列估计区间、最重要的推算假设、史料原值和年份。无数据用灰色并注明，明确分辨 0 与空缺。

地图和游戏读同一份有版本的数据。每行至少包含时间、地理 ID、控制方、指标、单位、低中高值、来源及推算方法。公开下载聚合表以及允许再分发的图层。验证同一州的控制份额加总、州与全国的覆盖率、行政区与势力的重复计算。游戏验收应同时看可用粮草能撑多久、国库能覆盖几季常规支出。获得州级表及可公开发布的几何后，静态双语图册和基本交互暂估另需 2–4 人日。地图和部署属于下一阶段。[地图技术、耕地模型与知识文件审计](208-three-kingdoms-design-audit.md)。

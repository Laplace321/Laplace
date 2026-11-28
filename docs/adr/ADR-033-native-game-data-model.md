# ADR-033: 原生游戏数据模型与效果目录（整体重构）

**状态**: 原型已实现，整体重构进行中
**日期**: 2026-11-28
**决策者**: Laplace
**关联**: [讨论稿](../architecture-discussions/ADR-033-evidence-backed-fgo-agent.md)、ADR-004（Schema Mirror）、ADR-010（知识与配置分离）、ADR-011（Chaldea 依赖边界）

---

## 一、背景

旧数据层把 Atlas 原始数据预消化为按效果烘焙的字段（`skillEffects`、`npCharges`、`totalSelfCharge` 等），每个查询 Skill 再各自换算单位、选等级、合并目标。仅 NP 充能就分散在 12 个文件，同一问题「宝具充能至少 50%」两个入口分别返回 2 名和 43 名从者。新效果、新机制都需要补丁和兜底。

## 二、决策

1. **整体重构一次上线**，不做新旧并行的增量迁移。旧 `servants_db.json` 及按效果拆分的查询 Skill 在新链路验收后整体下线。
2. **数据层对齐游戏原生结构**：实体 → 技能/宝具版本 → 函数 → Buff → 数值轴 + 作用对象 + 条件 → 条件触发子技能。保留原始整数与全部等级轴，不在构建期选择等级、版本或合并对象。
3. **效果目录统一解释语义**：匹配规则来自 `effect_schema.json` + `effect_overrides.json`；单位来自 `knowledge/value_units.json`（由 `sync_chaldea.py` 从 Chaldea `const_data.dart` 自动提取）与 Atlas `NiceBuffList.ActionList`（buffType → BuffAction）。未知 validate 规则、composite 循环在加载时报错；无法匹配的效果、未知作用对象、缺失子技能进入构建诊断。
4. **通用查询接口** `find_entities(effect, sources, beneficiary, min/max_value, level, np_level, overcharge, variant, aggregate)` 替代按效果拆分的查询 Skill，结果附带可回查的证据（技能版本、函数位置、原始值、换算值、作用对象、触发时机）。
5. **存储**：原始快照（`server/data/raw/{region}/`，含 manifest 与哈希）+ SQLite 事实库（`server/data/gamedata_{region}.sqlite`），均为生成物，不入库。构建写临时文件后原子替换。

## 三、原型结果（JP 快照 dataVer 2729）

- 475 名从者、6,142 个技能版本、13,915 条函数事实（其中 574 条为条件触发子技能），未知作用对象 0，构建约 2 秒（不含下载）。
- 兰陵王二技能强化前 Lv.1/6/10 = 10/15/20%，强化后 = 20/25/30%，与输入顺序无关；伊阿宋三技能 `ptOther` 不计入自充。
- 宝具充能 ≥50%：吉尔·德·雷（30%）不再被误收。
- 与旧库逐项对比 3,619 个（效果, 从者）对：61 项为新快照新增的强化版本；29 项旧库独有，抽查均为旧逻辑误标（如把对敌方的充能、解除自身防御强化标成玩家效果）或多形态从者的版本选择；10 项为旧库只有标签没有明细。

## 三点五、R2 关卡与敌人数据（2026-11-28）

- 关卡元数据全量来自 `nice_war`；敌人明细只对 `config/quest_sync.json` 选中的阶段拉取并按阶段缓存，新开的同名战争（如新职阶冠位戴冠战）自动纳入。
- 多段血条以登场单位 `enemyScript.shift` 为准，未解析引用进入诊断；未同步阶段查询时报「尚未同步」。
- JP dataVer 2729：16,080 个关卡元数据、1,191 个关卡阶段明细（冠位戴冠战 185 + 自由关卡 1,006）、8,756 个敌方单位、76 个多段血条敌人，未解析的血条引用 0，缺失阶段 0；剑阶冠位解放战解析出「仅限 Saber 编成」与 306,200 → 443,990 两段血条，认定战额外有冠位从者固定出击与四段血条；重复同步只补拉缺失阶段（第二次 0 次请求），两次构建内容哈希一致。

## 四、已知限制与下一步

- 多形态从者（如玛修）的技能按灵基/形态切换，仅凭 `priority` 无法区分「强化」与「形态」，需要引入 `condLimitCount` / `svtChange` 建模。
- 条件触发子技能只展开一层；`avoidFunctionExecuteSelf` 目前无法匹配任何函数（overlay 定义缺少触发类型来源）。
- 尚未覆盖礼装（R3）；关卡与敌人已在 R2 入库，敌人技能效果解析留给 R6；中文名依赖 `mappings.json`，新从者可能缺名（应改由 Mooncell 同步补齐）。
- 中文别名中「自充」「群充」实际隐含受益者条件，应在 Agent 工具层映射为 `beneficiary` 参数，而不是同义词。
- 定时同步（Atlas `info.json` 哈希检测）已实现下载与原子发布，调度（cron / CI schedule）待接入。

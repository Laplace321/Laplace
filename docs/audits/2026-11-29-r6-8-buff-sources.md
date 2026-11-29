# R6.8 战斗外增益：自上而下审计（2026-11-29）

> 对象：职阶星图、冠位强化盘、冠位从者加成、关卡场地效果（戴冠战试炼）。口径见 ADR-042 第 5 条与 `server/calc/boards.py`。

## 1. 问题类型 → 调用关系

| 玩家问题 | L6 | L4 | L3（口径） | L2 | L1 |
|:--|:--|:--|:--|:--|:--|
| 「戴冠战狂阶最终本，X 宝具能打多少」 | query_ir → Query IR「计算：伤害」（可带「职阶星图满树」「冠位从者」） | `ir_exec._damage_calc` → `damage_view.np_damage_view` | `boards.quest_battle_context` / `apply_battle_options`：冠位从者自动认定、场地效果是否无条件 | `store.field_buffs` / `restrictions`（myGrandSvt）/ `board_buffs` / `grand_graph` | `snapshot.fetch_field_ais`、`nice_class_board.json`、`nice_grand_graph.json` |
| 「这队能不能 3T 戴冠战」 | 同上「计算：周回」 | `ir_exec._farm_calc` → `farm_view.farm_view` → `battle.Simulator(field_buffs)` | 同上；御主技能效果提升作用于魔术礼装 | 同上 | 同上 |
| 「满树的话呢」 | 追问在上一轮 IR 上改「职阶星图满树」 | 同上 | 满树才计入并写明「按满树计算」 | `board_buffs(grand=False)` | 同上 |
| 「戴冠战怎么配队」 | 「推荐：通关」 | `farm_recommend_view` → 共享队伍 | 1.0 只用共享队伍（`shared_team_scope.json`「推荐来源」） | `chaldea_teams.lookup`（同关卡 ID 合并） | `chaldea_teams fetch` |

## 2. 缺陷类别与对应测试（`tests/test_calc_boards.py`）

| 缺陷类别 | 正例 / 反例 |
|:--|:--|
| 默认口径偷偷计入满树 | 默认无星图 Buff 且说明「不满树」；满树时宝具威力合计 +10%（狂阶） |
| 试炼给了非对应职阶 | 狂阶得到「狂战士的试炼」+50%，剑阶没有 |
| 冠位给错人 / 普通关卡也认定冠位 | 只标第一个符合职阶者；无 myGrandSvt 限制时不标 |
| 触发函数编号被当作加成数值 | 冠位强化盘 Buff 中不得出现「…Function」类 |
| 御主技能效果提升未生效 | 冠位从者受魔术礼装 Buff 为普通的 1.2 倍 |
| 有条件的场地效果被计入 | 条件 / 非开场行动标为 conditional，不计入并说明 |

## 3. 遗漏环节（留到 1.x）

- 冠位强化盘的连锁追加效果、毅力等「…Function」类效果不计入（伤害与 3T 只影响普通指令卡 / 生存）。
- 非主力（辅助位）的冠位强化盘「每回合 NP」只在其能作为打手时计入（模拟器只为有伤害宝具的从者建立常驻 Buff）。
- 编队限制（职阶限定、冠位从者固定出击）只用于认定冠位从者，不做编队合法性校验（随配队模拟移到 1.x）。
- 日服独有敌人无中文名时显示原文（L3 命名，既有问题）。

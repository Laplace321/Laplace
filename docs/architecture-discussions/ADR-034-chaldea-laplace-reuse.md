# ADR-034 讨论稿：R6 计算器如何利用 chaldea-laplace

2026-11-28 · 已决策（方案 C，见 [ADR-034](../adr/ADR-034-calculator-independent-with-chaldea-laplace-oracle.md)） · 关联：[REFACTOR_PLAN R6](../REFACTOR_PLAN.md)、[ADR-033](../adr/ADR-033-native-game-data-model.md)

> 命名约定：Chaldea 项目中的战斗模拟器称为 **chaldea-laplace**，与本项目 Laplace 区分。

## 一、背景

R6 需要首回合 NP 验算、宝具/指令卡伤害计算与多段血条击破判断，作为配队推荐的硬约束验证器。Laplace 提议直接利用 chaldea-laplace 的代码。[chaldea-laplace 文档](https://docs.chaldea.center/zh/laplace/)

## 二、调研结果（Chaldea commit `b3a096e`）

| 项目 | 事实 |
|---|---|
| 规模与语言 | `lib/app/battle/` 约 14,200 行 Dart；函数执行器、Buff、指令卡伤害、敌方 AI 等均已实现 |
| 运行依赖 | 依赖 Flutter（widgets、l10n、交互弹窗）与 Chaldea 自有的全局数据库 `db.gameData`，无独立 CLI 或服务接口；本机未安装 Flutter / Dart |
| 覆盖度 | 文档说明：我方从者技能与 buff 除个别宝具外理论上全部实现；**大量敌方技能与 buff 未实现** |
| 测试 | `test/app/battle/` 含约 670 个断言，主要场景为关卡 `9300040603`（含天空术敌人），例如「阿尔托莉雅 NP1 OC1 无芙芙对该敌造成 12,542 伤害」 |
| 互操作 | 支持分享链接：`/laplace/share?data=G<base64url(gzip(JSON))>&questId=&phase=`，JSON 为 `BattleShareData`（编队中从者 ID、灵基、技能/宝具等级、礼装等），网页版可直接打开模拟 |
| 许可证 | Chaldea 源码为 **AGPL-3.0**；Laplace 当前声明 **CC BY-NC-SA 4.0** |

**许可证约束**：把 chaldea-laplace 的 Dart 代码移植或翻译到 Laplace 构成衍生作品，须以 AGPL-3.0 发布。AGPL-3.0 与 CC BY-NC-SA 4.0 不兼容；AGPL 允许商业使用，项目将失去「非商业」限制。作为网络服务，AGPL 第 13 条还要求向使用者提供对应源码。游戏公式与数值属于事实，按公开公式独立实现、把测试中的场景与期望数值用作对照样本，均不构成代码衍生。

## 三、方案对比

| 方案 | 做法 | 优势 | 代价与风险 |
|---|---|---|---|
| A. 移植代码，项目改为 AGPL-3.0 | 把 battle 模块翻译为 Python，接入新数据层 | 覆盖面最大，复用成熟实现 | 须将 Laplace 整体改为 AGPL-3.0，放弃 NC 限制；14k 行跨语言翻译工作量大，后续需跟进上游；Flutter 交互逻辑需剥离 |
| B. 原样运行 chaldea-laplace 作为独立服务 | 在 Dart/Flutter 环境中封装无界面运行器，Laplace 通过接口调用 | 结果与 chaldea-laplace 一致 | 需维护 Flutter 运行环境与无界面封装；其数据来自 Chaldea 数据集，需与 Laplace 快照对齐；改动后的服务须按 AGPL 公开源码 |
| C. 独立实现 + chaldea-laplace 作对照（推荐） | Python 按公开公式实现 R6 所需子集（NP 获取、宝具/指令卡伤害、乘区、多段血条），直接读新数据层事实；chaldea-laplace 测试场景与期望值作黄金样本；推荐结果附「在 Chaldea Laplace 中打开」分享链接 | 许可证不变；计算器与原生事实同一数据源、可解释、可测试；玩家可一键在 chaldea-laplace 中复核 | 首批只覆盖配队推荐所需机制，复杂敌方机制、随机性需逐步补；对照样本需按 Laplace 快照重算输入 |

## 四、建议

采用方案 C。R6 目标是「推荐结论可验证」，而不是完整战斗模拟；子集计算器 + 黄金样本对照 + 分享链接复核，能在不改许可证的前提下复用 chaldea-laplace 的价值。若 Laplace 决定将项目改为 AGPL-3.0，可改走方案 A，计划中 R6 的范围与验收不变。

## 五、待决事项

- [x] Laplace 决定采用方案 C（独立实现 + 对照），许可证保持不变。
- [x] 结论写入 ADR-034 并更新 REFACTOR_PLAN 的 R6。

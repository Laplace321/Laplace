# ADR-034: R6 计算器独立实现，chaldea-laplace 作为对照基准

**状态**: 已决策
**日期**: 2026-11-28
**决策者**: Laplace
**关联**: [讨论稿](../architecture-discussions/ADR-034-chaldea-laplace-reuse.md)、[ADR-033](ADR-033-native-game-data-model.md)、[REFACTOR_PLAN R6](../REFACTOR_PLAN.md)

> 命名约定：Chaldea 项目中的战斗模拟器称为 **chaldea-laplace**，与本项目 Laplace 区分。

## 背景

R6 需要首回合 NP 验算、伤害计算与多段血条击破判断，作为配队推荐的硬约束验证器。chaldea-laplace 已实现完整战斗模拟（约 14,200 行 Dart），但源码为 AGPL-3.0，与 Laplace 的 CC BY-NC-SA 4.0 不兼容，且依赖 Flutter 与 Chaldea 自有数据库，没有无界面接口。

## 决策

1. **独立实现**：R6 计算器用 Python 按公开的游戏公式（AGENTS.md「FGO 领域知识参考」）实现配队推荐所需子集——NP 获取与充能、宝具/指令卡伤害、A/B/C/D 乘区、多段血条击破，直接读取 `server/gamedata` 的原生事实。
2. **不复制、不逐行翻译 chaldea-laplace 源码**，许可证保持 CC BY-NC-SA 4.0。
3. **对照基准**：采用 chaldea-laplace 测试中的场景与期望数值作为黄金样本（例如关卡 `9300040603` 阿尔托莉雅 NP1 OC1 无芙芙对天空术造成 12,542 伤害），输入按 Laplace 快照重建；需要更多样本时，可在本地 Flutter 环境运行 chaldea-laplace 离线生成，生成工具不随 Laplace 分发。
4. **玩家复核**：配队推荐结果附「在 Chaldea Laplace 中打开」链接，按其公开的分享格式（`/laplace/share?data=G<base64url(gzip(BattleShareData JSON))>&questId=&phase=`）生成，让玩家在 chaldea-laplace 中一键模拟。

## 影响

- R6 范围：首批覆盖配队推荐所需机制；复杂敌方机制、随机性按评测失败样本逐步补充，资料不足时明确说明而非猜测。
- 若未来项目改为 AGPL-3.0，可重新评估移植方案，R6 的验收标准不变。

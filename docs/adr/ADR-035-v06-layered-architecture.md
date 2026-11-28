# ADR-035: v0.6 正式分层架构与分层修复纪律

**状态**: 已采纳
**日期**: 2026-11-28
**决策者**: Laplace
**关联**: [讨论稿（HTML）](../architecture-discussions/ADR-035-v06-layered-architecture.html)、[审计报告](../audits/2026-11-28-v06-architecture-audit.md)、ADR-033、ADR-034、AGENTS.md §16 / §17

## 背景

「介绍下千子村正」一个问题暴露了 7 类缺陷：数值归属错误、语义过度概括、ID 泄露、字段缺失、条件丢失、触发持续时间缺失、宝具名未中文化。旧架构把同步、事实、语义混在一次烘焙中，再由查询、上下文、Prompt、前端各打补丁，同一语义多处实现。

## 决策

1. **正式分层**（自下而上，上层只消费下层，不反向修改）：

   | 层 | 职责 | 主要模块 |
   |---|---|---|
   | L0 数据源 | Atlas（JP / CN）、Mooncell、Chaldea 源码 | — |
   | L1 同步层 | 变更检测、下载、校验、原子发布、回退、告警 | `snapshot.py` `mooncell.py` `builder.py` `sync.py` |
   | L2 事实层 | 与游戏结构一一对应的原生事实，保留原始整数与全部等级 / 版本 | `ingest.py` `quests.py` `store.py` |
   | L3 语义层 | 效果是什么、单位、数值归属、命名、作用对象含义、查询预设 | `catalog.py` `targets.py` + `config/` |
   | L4 工具层 | 少量通用工具，按参数投影为全中文、带依据的结果；大模型、卡片、计算器的唯一入口 | `query.py`（`find_entities` `get_entity` …） |
   | L5 计算层 | NP / 伤害验算、配队候选（ADR-034） | R6 |
   | L6 编排层 | 分类、选工具、追问、多轮、预算、生成 | StateGraph、分类器、Prompt |
   | L7 展示层 | 对话、SSE、卡片、复核链接 | `demo/` |
   | 横切 | Trace、BI、告警、同步状态、审计与评测 | `logger` `bi_index` `audit.py` |

2. **分层修复纪律**（AGENTS.md §17）：问题在哪层产生就在哪层修，上层不替下层打补丁；修复附根因层测试，可泛化的缺陷写成全量检查。

3. **`get_entity` 默认值**：练度未说明时默认按满级（技能 Lv.10、宝具 NP1 / OC1、强化后版本、满破）返回，并在结果中明确写出这些条件；玩家问题明确涉及练度时由 L6 追问或按玩家给出的条件重算。

4. **阶段门禁**（AGENTS.md §16 第 6–7 条）：每个阶段更新自上而下调用关系审计，并补「场景 × 缺陷类别」正反例；审计 CLI `python -m server.gamedata audit`，gap 类计数以棘轮基线约束（只降不升），hard 类必须为 0。

## 影响

- 新增阶段 R4.5「架构审计与缺陷导向测试」（已完成首轮），R5 范围按审计结论扩大（见 REFACTOR_PLAN）。
- `docs/architecture.html` / `architecture.json` 以本分层为 v0.6 正式架构；v0.5 线上链路作为「现状」保留至 R8。
- AGENTS.md §5（按维度拆分 Skill）与本决策方向冲突，R8 下线旧链路时修订。

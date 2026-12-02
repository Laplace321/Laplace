# Memory — 项目记忆（热层索引）

> **分层记忆架构**：本文件为热层，每次会话必读（~50 行）。
> - 🔴 **热层** `MEMORY.md` — 当前迭代计划 + 活跃问题 + 技术备忘 + ADR 索引
> - 🟡 **温层** `docs/adr/ADR-*.md` — 架构决策详情，涉及相关架构时按需读取
> - 🟢 **冷层** `docs/CHANGELOG.md` — 里程碑历史归档，回顾历史时才读

## 当前迭代计划 (Next Steps)

0. **[已上线] v1.0（2026-11-29，main `8458b52`）**: 重构 R0–R8 完成（看板 `docs/REFACTOR_PLAN.md`，架构 `docs/architecture.html`）。数据问题只走查询中间语言；事实库由同步服务每 6 小时构建（`/opt/laplace-sync` 与应用同一提交，部署含解析器变更时先更新同步服务并同步）；配队推荐只用 Chaldea 共享队伍；冠位强化盘按全部满额、职阶星图默认不满树；99% NP 可开宝具。回滚镜像 `laplace:pre-v1.0`。JP 有明细关卡阶段 6296 → 6162 为预期（只有首次掉落的一次性关卡不再同步敌人明细，Laplace 确认可接受）。下一步 1.x（`docs/ROADMAP_1x.md` v3，ADR-044）：1.1 评测体系（盲测题：B 站视频评论 + 线上提问日志）→ 1.2 剧情与知识库（官方剧本、攻略并入、用语展开、并行多步）→ 1.4 稳与快 → 1.5 共享队伍深度接入（后置）；Mooncell 黑话 / 人物不作回答来源（时效差），本机预算、玩家数据移出 1.x。
1. **Phase 5 全部完成**：P1（5/5）+ P2（4/4：LLM Retry、前端体验补齐、异步日志、工程自动化）。下一步进入 Phase 6。详见 `需求描述.md`。
2. **多语言 UI 本地化支持 (I18n)**: 按照系统本地的语言（Locale）做显示。
3. **更多查询维度的支持**: 增加指令卡性能、宝具 NP 回收等进阶硬核数值查询。

- **WEB-02 对话分享**：基础分享及 v1.0.14 链接预览已上线；v1.0.15 对话 1200 × 600 紧凑封面方案已确认（仅展示已选短结果，首页不变），未部署，iMessage 实际展示待验证。见[项目管理](docs/PROJECT_MANAGEMENT.md#web-02-对话分享)。

## 活跃问题 & 注意事项

- **macOS pip 外部管理**: 需使用 `python3 -m venv .venv` 创建虚拟环境
- **昵称被 LLM 改写导致搜不到从者**: 双层防护已实施（Prompt 约束 + 归一化匹配）
- **线上访问日志格式报错**: uvicorn 日志配置在部分记录上抛 `KeyError: 'client_addr'`（非致命，2026-11-28 前已存在），待修
- **国服活动名部分为日文**: Atlas 国服导出的部分登录奖励 / 宣传条目未翻译（L0 数据缺口）；IR 默认只列可参与活动，影响已降低，切换前需评估是否补译
- **大模型渠道**: 2026-11-28 本地 `.env` 已换新 obaocloud 密钥，模型改为 gpt-6.1-sol,claude-sonnet-5.5,gpt-5.4-mini（旧名 gpt-5.5 / claude-haiku-4-5 / minimax-m2.7 在该渠道不存在）；百炼 qwen-plus 报欠费 / 额度超限。2026-11-28 已经授权同步到线上 `.env`（备份 `/opt/laplace/.env.bak-20261128-models`）并按标准命令重建 `laplace` 容器，健康检查 200
- **导入 Chaldea 备份为低优先级支线**: 开关 `LAPLACE_USERDATA_IMPORT` 默认关闭；v1 羁绊计算只给最优解与等价替换（ADR-038 修订）
- **结果卡片与多从者对比（2026-12-01，已上线 main `5282250`）**: 仅应用部署，未改事实库构建输入，同步服务仍在 `87a4c7b`（无需更新）；公网对比 / Ruler贞德 / Pretender 列表冒烟通过
- **本机事实库需随解析器重建**: 2026-12-01 本机 CN/JP 事实库仍为 r6n，真实评测集 4 题失败；`python -m server.gamedata build --region CN` 与默认 JP 各跑一次后恢复。跑全量测试前先核对 `parser_version`
- **待确认（伤害）**: 狂阶攻击系数数据为 1.5（先验为 2.0）；特殊威力是否独立乘区
- **「辅助」歧义**: 查询中间语言中既可指辅助型从者也可指辅助型宝具（gpt-5.4 评测中误判），待处理
- **羁绊求解器卡死修复（2026-11-30，**已上线 v1.0.3**，main `5658d03`，同步服务 JP/CN updated、应用已部署、柱子战共享队伍数据包已发布，线上冒烟通过；checkpoints 备份 /opt/laplace/backup-checkpoints-v1.0.3）**: 双C呆 / 必选重复导致无解且无时间上限；现有 12 秒求解上限 + 40 秒节点兜底，求解类问题不得再无限等待（评测里含该句）
- **计算器提前（2026-11-30，Laplace）**: 羁绊配队必须先保证 3T 通关（暴击流，需补暴击模拟），再最大化羁绊礼装；详见 `docs/ROADMAP_1x.md` 1.0.x。待 Laplace 提供「水一杯」是谁与村正通关队伍样例
- **终章柱子战共享队伍（2026-11-30，已随 v1.0.3 上线；玩家按职阶问「如何打狂阶柱子」，已支持职阶说法）**: 决断战无共享队伍，收的是追忆战 α（8 柱共 107 支，`fetch --kind 终章决断战`）；部署后须 `chaldea_teams build` + `publish` 才会上线（数据包不进 Git）
- **羁绊礼装「且」条件（2026-11-30，**已上线 v1.0.2**，main `c48a2f3`，同步服务已同步 JP/CN r6n，线上冒烟通过；checkpoints 备份 /opt/laplace/backup-checkpoints-v1.0.2）**: 检查报告等 3 张礼装的「A 且 B」条件此前丢失，线上羁绊配队 / 礼装详情对它们是错的；修复在 L2（`FuncFact.target_groups`），**部署需先更新同步服务并同步**（解析器 r6n）
- **终章柱子战（2026-11-30）**: 「终章柱子战」默认指第二部终章决断战（Laplace）；进度表以 UP 主「叫我棉被」截图为准（已与日服技能 94152201–07 核对）。敌方机关（开场吸 NP、防御类 BUFF）只说明不计入伤害；国服开放前关卡名用「第 n 柱（Lbn）+ 日文原名」，国服上线后需换官方译名。**已上线 v1.0.1**（2026-11-30，main `7d2bd81`，同步服务同一提交、JP/CN 均 updated 无问题；线上冒烟通过；checkpoints 备份 /opt/laplace/backup-checkpoints-v1.0.1）
- **共享队伍首回合 NP 核对**: 全部 660 支重放，首个宝具不足 99% 的开宝具位 200 → 17（2026-11-29 修复：按记录的技能版本重放；冠位从者羁绊礼装可改为「冠位接续」开场 NP 50%，数值取自常量 `GRAND_FRIENDSHIP_EQUIP_SKILL_ID` 引用的技能，解析器 r6l）。剩余为变身换技能（普勒拉蒂）、每回合回复 NP 等未模拟机制，回答直接说「不足 99%，放不出宝具」；棘轮基线 `tests/fixtures/shared_team_np_baseline.json`。**部署需先更新同步服务并同步**（解析器版本变更）
- **「什么是周回本」等名词解释**: 链路 C 攻略库未收录，黑话作为回答来源后置（ADR-044：时效差）
- **本地环境 SQLite WAL**: macOS 目录挂载不支持 WAL，`deploy/local` 的会话检查点已放到 Docker 卷；线上 Linux 不受影响

## ADR 索引

> 详情见 `docs/adr/ADR-NNN-*.md`，仅在涉及相关架构时按需阅读。

| # | 标题 | 日期 | 状态 |
|:--|:-----|:-----|:-----|
| 001 | [FGO NP 数据精度约定](docs/adr/ADR-001-fgo-np-data-precision.md) | 2026-05-05 | 已采纳 |
| 002 | [数据获取方式](docs/adr/ADR-002-data-fetching-strategy.md) | 2026-05-05 | 已采纳 |
| 003 | [AI Native 架构](docs/adr/ADR-003-ai-native-architecture.md) | 2026-05-05 | 已采纳 |
| 004 | [Schema Mirror — 知识提取](docs/adr/ADR-004-schema-mirror.md) | 2026-05-05 | 已采纳 |
| 005 | [全链路日志追踪](docs/adr/ADR-005-structured-logging.md) | 2026-05-05 | 已采纳 |
| 006 | [数据后端预消化](docs/adr/ADR-006-pre-digestion.md) | 2026-05-05 | 已采纳 |
| 007 | [LLM Contract — JSON Schema + Pydantic](docs/adr/ADR-007-llm-contract.md) | 2026-05-05 | 已采纳 |
| 008 | [Phase 5 优先级重排](docs/adr/ADR-008-phase5-priority.md) | 2026-05-06 | 已采纳 |
| 009 | [Filter Registry 模式](docs/adr/ADR-009-filter-registry.md) | 2026-05-06 | 已采纳 |
| 010 | [知识与配置物理分离](docs/adr/ADR-010-knowledge-config-separation.md) | 2026-05-06 | 已采纳 |
| 011 | [Chaldea 依赖边界](docs/adr/ADR-011-chaldea-dependency-boundary.md) | 2026-05-06 | 已采纳 |
| 012 | [LLM 迁移至 Responses API](docs/adr/ADR-012-responses-api-migration.md) | 2026-05-06 | 已采纳 |
| 013 | [Thinking Steps SSE](docs/adr/ADR-013-thinking-steps-sse.md) | 2026-05-06 | 已采纳 |
| 028 | [声明式管线架构迁移](docs/adr/ADR-028-declarative-pipeline-migration.md) | 2026-06-12 | 已实施 |
| 029 | [Trace ContextVar 协程级传播 + Phase 常量化](docs/adr/ADR-029-trace-contextvar.md) | 2026-06-15 | 已实施 |
| 030 | [BI 索引层（JSONL + SQLite）](docs/adr/ADR-030-bi-sqlite-index.md) | 2026-06-15 | 已实施 |
| 031 | [跨轮从者基础数据注入 Pipeline C](docs/adr/ADR-031-cross-turn-servant-brief-injection.md) | 2026-06-12 | 已实施 |
| 032 | [分类器 FALLBACK 链路 + 评分 BI 同步双修复](docs/adr/ADR-032-classifier-fallback-and-rating-bi-sync.md) | 2026-06-12 | 已实施 |
| 033 | [原生游戏数据模型与效果目录（整体重构）](docs/adr/ADR-033-native-game-data-model.md) | 2026-11-28 | 原型已实现 |
| 034 | [R6 计算器独立实现，chaldea-laplace 作对照基准](docs/adr/ADR-034-calculator-independent-with-chaldea-laplace-oracle.md) | 2026-11-28 | 已决策 |
| 035 | [v0.6 正式分层架构与分层修复纪律](docs/adr/ADR-035-v06-layered-architecture.md) | 2026-11-28 | 已采纳 |
| 037 | [问题 → 查询：受约束 Query IR + 确定性编译（中文字段）](docs/adr/ADR-037-query-ir.md) | 2026-11-28 | 已实施（R5.5；MCP 本机方案待 R7） |
| 038 | [羁绊计算与最大羁绊配队（R6.1，导入 Chaldea 备份，v1 不含冠位）](docs/adr/ADR-038-bond-calculator.md) | 2026-11-29 | 已决策 |
| 039 | [周回本 3T 模拟与配队推荐（全量周回本敌人、满练最优、验证 + 推荐、活动特攻计入）](docs/adr/ADR-039-farming-3t-simulation.md) | 2026-11-29 | 已实施 |
| 040 | [配队推荐：指定角色、配队思路知识、本机预算 + 在线检索、多核优先](docs/adr/ADR-040-team-recommendation.md) | 2026-11-29 | 已决策 |
| 041 | [知识检索：黑话 llm-wiki + BM25，剧情 RAG + 摘要导航](docs/adr/ADR-041-knowledge-retrieval.md) | 2026-11-29 | 已决策 |
| 042 | [配队推荐以 Chaldea 共享队伍为主、模拟器兜底；收集范围与增益口径](docs/adr/ADR-042-shared-teams-first.md) | 2026-11-29 | 已决策 |
| 044 | [知识库：黑话只做用语展开、剧情用官方剧本、攻略并入、并行多步](docs/adr/ADR-044-knowledge-base.md) | 2026-11-29 | 已决策 |
| 046 | [共享队伍逐槽筛选与实战职责依据](docs/adr/ADR-046-shared-team-member-constraints.md) | 2026-12-01 | 已上线（v1.0.6，`3df758d`） |
| 047 | [对话分享使用匿名且可撤销的独立快照](docs/adr/ADR-047-dialogue-sharing.md) | 2026-12-02 | 基础分享及 v1.0.14 链接预览已上线；v1.0.15 紧凑封面未部署 |

## 技术备忘

- **LLM 意图解析链路**: 用户输入 → LLM 解析为 JSON 指令 → Query Executor 执行 → LLM 格式化结果 → 返回对话框
- **数据精度**: FGO NP 值以 1/10000 为单位存储，`Value=3000` 表示 30%
- **Atlas Academy 批量端点**: `https://api.atlasacademy.io/export/JP/nice_servant_lang_en.json`
- **Schema Mirror 知识源**: Chaldea `effect.dart` (SkillEffect 40+分类)、`func.dart` (FuncType 165+)、`buff.dart` (BuffType 200+)、`common.dart` (SvtClass 50+)
- **Chaldea 关键数据路径**: `servant.skills[] → skill.functions[] → function.svals[9].Value` (Lv.10数值)
- **效果分类体系**: 攻击(20种) / 防御(11种) / 异常(15种) / 辅助(9种) = 55+ 子分类
- **测试命令**: 默认回归测试使用 `.venv/bin/python -m pytest`；真实 LLM smoke test 使用 `RUN_LIVE_LLM_TESTS=1 .venv/bin/python -m pytest tests/test_llm_client_live.py -s`
- **Trace 体系（v0.5.1）**: trace_id 走 ContextVar 自动传播（`bind_trace_id` / `get_trace_id`）；phase 必须用 `server.logger.Phase` 常量；DAG 节点用 `@with_trace`；详见 ADR-029
- **BI 索引（v0.5.1）**: JSONL 是事实源，SQLite (`server/logs/bi_index.sqlite`) 是 final 事件派生索引；admin 聚合走 SQL；`python -m server.bi_index reindex` 全量重建；详见 ADR-030
- **日志轮转**: 文件名 `query_trace.YYYY-MM-DD.jsonl`，legacy 单文件作为 fallback；清理 `python -m server.logger cleanup --keep-days 30`
- **新数据层（ADR-033）**: `python -m server.gamedata build [--fetch]` 生成 `server/data/gamedata_JP.sqlite`；单位表 `knowledge/value_units.json` 由 `sync_chaldea.py` 生成；查询入口 `server.gamedata.query.find_entities` / `find_quests` / `get_quest_phase`；关卡明细同步范围 `config/quest_sync.json`，缓存 `server/data/raw/JP_quests/`；查询预设 `config/effect_query_presets.json`；国服 `--region CN`（Atlas 国服关卡无敌人明细）
- **线上服务器**: Cindy SSH 主机 `laplace-prod`（root@47.239.178.73，密钥 `~/.ssh/id_ed25519`）；线上检出 `/opt/laplace`（main），同步检出 `/opt/laplace-sync`（develop@e1e5ce5，2026-11-28 更新）；任何线上变更须先获授权

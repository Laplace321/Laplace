# Memory — 项目记忆（热层索引）

> **分层记忆架构**：本文件为热层，每次会话必读（~50 行）。
> - 🔴 **热层** `MEMORY.md` — 当前迭代计划 + 活跃问题 + 技术备忘 + ADR 索引
> - 🟡 **温层** `docs/adr/ADR-*.md` — 架构决策详情，涉及相关架构时按需读取
> - 🟢 **冷层** `docs/CHANGELOG.md` — 里程碑历史归档，回顾历史时才读

## 当前迭代计划 (Next Steps)

0. **[进行中] v0.6 整体重构（ADR-033）**: 进度看板 `docs/REFACTOR_PLAN.md`（R0–R8）。R0–R4 已完成并合并 develop；R4 同步已在服务器运行（cron 每 6 小时，状态 `server/data/gamedata_sync_status.json`）；R4.5 首轮审计完成（`python -m server.gamedata audit`，棘轮基线）；R5.1 链路 B 内容域已迁入（`content.py` / `content_query.py`）；R5.2 L2 详情字段、R5.3 L3 语义层完成（`config/effect_semantics.json` 仅新数据层读取，R8 合并进 overlay）；R5.4 L4 实体工具完成（`entity_view.py`）；R5.5 查询中间语言完成（ADR-037：`ir.py` / `ir_exec.py`，评测 `python -m server.gamedata eval-ir`）；R5.6 编排层接入完成（`nodes/query_ir.py`，开关 `LAPLACE_QUERY_PATH=ir` 默认关闭，R8 切换并删除旧链路；模型顺序见 `docs/audits/2026-11-28-llm-model-selection.md`）；R5.7 Chaldea 分享链接讲解完成（`gamedata/share_link.py`、`nodes/share_link.py`，L2 新增魔术礼装，解析器 r5g）；R6.0 计算输入完成（`gamedata/constants.py`，解析器 r6a）；R6.1 羁绊计算与最大羁绊求解完成（`server/calc/`、`server/userdata/`，解析器 r6b）；R6.2 首回合 NP 完成（`server/calc/np.py`，解析器 r6c）；R6.3a 伤害公式与核对完成（47 / 47，报告 `docs/audits/2026-11-29-damage-verification.md`；特殊威力并入 C 区，Laplace 确认）；R6.3b-1 编队 Buff 归集完成（`server/calc/attack.py`，整场样本 6 / 6，解析器 r6d）；R6.3b-2 逐波击破与对话接入完成（`server/calc/damage_view.py`，IR 计算类型「伤害」；国服无敌人明细，借用日服同 ID 关卡）；昵称来源补齐（Mooncell 从者页面昵称 + `config/entity_aliases.json` 手工昵称，解析器 r6e）；R6.3c–R6.4 周回本 3T 完成（ADR-039；`calc/np_gain.py` `battle.py` `farm_view.py` `farm_recommend.py`，解析器 r6g；日服全量周回本敌人）；R6.5 指定打手 / 辅助完成（`calc/roles.py`）；R6.7 本机预算与发布完成（`calc/farm_plans.py`，结果包 `server/data/farm_plans_{区服}.sqlite` 不进 Git，发布见 `deploy/farm-plans/README.md`）；R6.6 配队思路入库列为后续计划；本地类线上环境 `deploy/local/up.sh`（OrbStack + compose，nginx 8088，数据在 ~/LaplaceLocal，默认新链路）；活动名 / 简称查询完成（`gamedata/event_names.py`，Mooncell 活动页 + Atlas，解析器 r6h），白名单 = 日服全部活动最终本 + 全部 90++；下一步 R6.8 多核与冠位戴冠战编队限制；之后 ADR-041 知识检索、R7；本机 MCP 在 R7 实现。每阶段须同步架构图/需求描述/更新日志（AGENTS.md §16）。
1. **Phase 5 全部完成**：P1（5/5）+ P2（4/4：LLM Retry、前端体验补齐、异步日志、工程自动化）。下一步进入 Phase 6。详见 `需求描述.md`。
2. **多语言 UI 本地化支持 (I18n)**: 按照系统本地的语言（Locale）做显示。
3. **更多查询维度的支持**: 增加指令卡性能、宝具 NP 回收等进阶硬核数值查询。

## 活跃问题 & 注意事项

- **macOS pip 外部管理**: 需使用 `python3 -m venv .venv` 创建虚拟环境
- **昵称被 LLM 改写导致搜不到从者**: 双层防护已实施（Prompt 约束 + 归一化匹配）
- **[已修复] 技能强化导致自充重复计算**: `data_loader.py` 的 `extract_np_charges()` 已用 `skillNum` 去重，同一技能槽仅保留最新版本。待办：不同服务器多版本技能的选择逻辑需要产品设计
- **线上旧链路数据仍需手动刷新**: 2026-11-28 已手动刷新（备份 `/opt/laplace/server/data/backup-20261128/`）；旧 `data_loader` 的 Atlas CN 缓存无过期机制，刷新需先清 `server/data/atlas_cn/*.json`。R8 切到新数据层后由定时同步覆盖
- **线上访问日志格式报错**: uvicorn 日志配置在部分记录上抛 `KeyError: 'client_addr'`（非致命，2026-11-28 前已存在），待修
- **国服活动名部分为日文**: Atlas 国服导出的部分登录奖励 / 宣传条目未翻译（L0 数据缺口）；IR 默认只列可参与活动，影响已降低，切换前需评估是否补译
- **大模型渠道**: 2026-11-28 本地 `.env` 已换新 obaocloud 密钥，模型改为 gpt-6.1-sol,claude-sonnet-5.5,gpt-5.4-mini（旧名 gpt-5.5 / claude-haiku-4-5 / minimax-m2.7 在该渠道不存在）；百炼 qwen-plus 报欠费 / 额度超限。2026-11-28 已经授权同步到线上 `.env`（备份 `/opt/laplace/.env.bak-20261128-models`）并按标准命令重建 `laplace` 容器，健康检查 200
- **导入 Chaldea 备份为低优先级支线**: 开关 `LAPLACE_USERDATA_IMPORT` 默认关闭；v1 羁绊计算只给最优解与等价替换（ADR-038 修订）
- **待确认（伤害）**: 狂阶攻击系数数据为 1.5（先验为 2.0）；特殊威力是否独立乘区
- **「辅助」歧义**: 查询中间语言中既可指辅助型从者也可指辅助型宝具（gpt-5.4 评测中误判），待处理
- **旧数据层已知误标（重构中不再修补）**: 两个 NP 查询入口单位不一致（2 vs 43）；对敌方充能、解除自身防御强化被标成玩家效果。新链路见 ADR-033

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

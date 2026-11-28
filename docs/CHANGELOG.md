# Changelog — 项目里程碑

> 记录项目关键节点和版本演进历史。按时间倒序排列。

| 日期 | 事件 | 备注 |
| :--- | :--- | :--- |
| 2026-11-28 | v0.6 重构 R5.2：L2 详情字段与国服中文名关联 | 新增 `entity_detail` 表（基础数值、配卡、属性、常驻 / 条件附加特性、产星、Hit 分布）；技能冷却与宝具卡色 / 范围 / NP 获取率；函数事实每级回合与次数、条件触发生效窗口；技能 / 宝具 / 道具按 ID 关联国服官方中文名，国服未实装保持空；同步顺序改为先国服后日服；审计：详情字段缺失 9 类 → 0（D7）、回合 / 次数未成字段 12,615 → 0（D8）、技能 / 宝具无中文名 5,958 → 252（D6b，余为国服未实装）、道具名非中文 1,671 → 104（D18）；千子村正核对：ATK 11,373 / HP 14,680、配卡 QAABB、冷却 7→5 / 8→6 / 8→6、宝具「无元剑制」A+ / EX 全体、活动期间附加特性 2844 与常驻特性分开、焰 EX 出卡后充能 10% 生效窗口 3 回合；新增 6 项测试。无玩家可见变化 |
| 2026-11-28 | v0.6 重构 R5.1：原链路 B 内容域迁入新数据层 | 新增 `server/gamedata/content.py` / `content_query.py`：战争、活动与兑换商店、卡池 UP（featuredSvtIds）、道具、从者素材需求、关卡掉落统计入事实库，查询支持按时间（区服本地时区）、UP 对象、道具用途、刷取效率与练度范围；快照新增活动 / 卡池 / 道具导出；日服 1,519 个活动、4,342 个卡池、1,989 种道具、17,892 条素材需求、13,334 条掉落统计；国服 2,246 个活动、3,216 个卡池、1,871 种道具、16,875 条素材需求、12,557 条掉落（借用日服统计并标注来源）；构建峰值内存约 1.16 GB（活动等导出逐个加载释放）；实测：国服当前活动与兑换商店、千子村正 4 期 UP 卡池、凤凰羽毛需求与常驻刷取地点、千子村正满练度 QP 167,600,000（与五星 QP 表手算一致）；审计中新发现并已在根因层修复：一次性关卡（通关即关闭）被当作刷取地点（L2 补 `after_clear`，L4 默认只推荐可反复挑战的关卡）；章节名占位值「-」被当作名称（L2 显示名规则，D16 锁定为 0）；审计新增 D16–D19；新增 9 项测试。无玩家可见变化 |
| 2026-11-28 | v0.6 重构 R4.5：正式分层架构、架构审计与缺陷导向测试 | ADR-035 将 L0–L7 分层定为 v0.6 正式架构；AGENTS.md 新增 §17 分层修复纪律、§16 新增审计与缺陷导向测试门禁；`get_entity` 默认满级并写明条件；审计 CLI `python -m server.gamedata audit`、棘轮基线 `tests/fixtures/gamedata_audit_baseline.json`、不变量测试 `tests/test_gamedata_invariants.py`；日服扫描：效果目录未识别的玩家可见函数 1,896（去附加技能约 950，含眩晕 / 封技 / 封宝具 / 减充能）、同函数多标签 536、无中文名特性 23、技能宝具名非中文 5,958、详情字段缺 9 类、回合次数未成字段 12,615、别名冲突 3；hard 项（未声明作用对象、无法匹配效果）均为 0；自上而下审计 16 类问题，发现遗漏调用关系：属性筛选、职阶克制、跨区服、素材、魔术礼装、伤害计算输入、出处输出、链路 B 迁移决策；审计报告 `docs/audits/2026-11-28-v06-architecture-audit.md`。无玩家可见变化 |
| 2026-11-28 | v0.6 重构 R4 上线：服务器定时同步运行 & 线上旧数据刷新 | 2026-11-28 已在线上服务器安装（Laplace 授权）：`/opt/laplace-sync` 检出 develop@ad50969，镜像 `laplace-gamedata-sync:latest`，`/etc/cron.d/laplace-gamedata-sync` 每 6 小时运行；首次同步约 4.5 分钟、容器内存峰值约 450 MB，JP / CN 统计与本地构建一致、无诊断问题；无变化时一次约 15 秒；磁盘占用约 400 MB。经授权刷新线上旧链路数据（从者 458 → 475、国服活动与卡池更新，检索索引 6,645 → 7,559）并重启容器，健康检查 200。玩家可见变化：现有对话能查到 7 月以后的新从者、新礼装与国服活动（数据刷新，无功能变更） |
| 2026-11-28 | v0.6 重构 R4：自动同步与运维 | 新增 `server/gamedata/builder.py` / `sync.py` / `mooncell.py`：定时同步命令（文件锁、逐区服构建、与上一版对比诊断、状态文件、Bark/Telegram 告警与恢复通知、失败保留上一版）；Mooncell 两张汇总数据页按修订号同步中文名与社区昵称（`entity_alias`）；解析器版本变化强制重建；部署套件 `deploy/gamedata-sync/`（独立容器、内存上限、flock、cron 每 6 小时、logrotate）；本地实测：JP / CN 两区服无变化时一次同步约 5 秒、只请求 Atlas `info.json` 与 Mooncell 修订号；解析器版本升级自动触发重建；Mooncell 补齐后日服从者中文名 475/475 全部覆盖，礼装缺中文名 176 张（Mooncell 亦未翻译），收录社区昵称 665 条；单区服构建峰值内存约 1.1 GB；新增 9 项测试。服务器安装待授权，无玩家可见变化 |
| 2026-11-28 | v0.6 重构 R3：从者与礼装数据补全 | 礼装导入（满破/未满破独立版本，`kind=ce`）；`limit_count` 灵基/满破版本维度；查询预设 `config/effect_query_presets.json`（自充/群充/他充/初始NP）；国服官方中文名按 ID 补全；国服独立快照与关卡阶段推算；条件触发最多 3 层递归展开；overlay 修正 `avoidFunctionExecuteSelf`；日服 475 名从者 + 2,721 张礼装（11,012 个技能版本、22,201 条函数事实、734 条条件触发，其中 3 条为多层），无法匹配的效果 0；万华镜满破 100% / 未满破 80%；初始 NP ≥50% 礼装 120 张，覆盖旧库全部 114 张（新增 6 张为新快照礼装）；「自充」预设与显式参数结果一致（≥50% 共 152 名）；从者缺中文名 9 名、礼装 210 张（日服新内容，R4 由 Mooncell 补齐）。国服独立构建 447 名从者、2,522 张礼装、15,329 个关卡（中文名完整）；Atlas 国服关卡无敌人明细，查询明确提示；新增 9 项测试。无玩家可见变化 |
| 2026-11-28 | v0.6 重构 R2：关卡与敌人数据 | 新增 `server/gamedata/quests.py` 与可运营配置 `server/config/quest_sync.json`：全量导入 Atlas `nice_war` 关卡元数据，按战争名/关卡类型选择阶段并按阶段缓存拉取敌人明细（只补拉缺失）；事实库新增关卡、阶段、编队限制、敌人表，多段血条按 `enemyScript.shift` 解析，未解析引用与缺失阶段进入诊断；JP dataVer 2729：16,080 个关卡元数据、1,191 个关卡阶段明细（冠位戴冠战 185 + 自由关卡 1,006）、8,756 个敌方单位、76 个多段血条敌人，未解析的血条引用 0，缺失阶段 0；剑阶冠位解放战解析出「仅限 Saber 编成」与 306,200 → 443,990 两段血条，认定战额外有冠位从者固定出击与四段血条；重复同步只补拉缺失阶段（第二次 0 次请求），两次构建内容哈希一致；新增 8 项测试。无玩家可见变化 |
| 2026-11-28 | v0.6 重构 R0–R1：原生数据模型与效果目录原型 | 技术审计与整体重构决策（ADR-033、架构讨论稿、`docs/REFACTOR_PLAN.md`）；新增 `server/gamedata/`：对齐游戏原生结构（技能/宝具版本 → 函数 → Buff → 数值轴 → 条件触发子技能）、效果目录（未知规则加载即报错，单位由 Chaldea 百分比基数与 Atlas BuffAction 推导）、SQLite 事实库与 `find_entities` 通用查询（附证据）；`sync_chaldea.py` 生成 `value_units.json`；新增 AGENTS.md §16 计划阶段文档同步纪律；22 项测试。尚未接入对话链路，无玩家可见变化 |
| 2026-06-15 | v0.5.1 全链路埋点与 BI 适配性改造 | trace_id 走 ContextVar 协程级自动传播（ADR-029），告别 state 显式透传；Phase 常量化 + 11 节点全量接入 `@with_trace` 装饰器统一 input/output/error schema；删旧 API `log_chat_trace_async`；新增 `PipelineState.metric_labels`，classify/execute/clarify/generate 各阶段回填维度，异常路径回填 `error_reason`；新增 `server/bi_index.py` SQLite 索引层（ADR-030），final 事件同步 upsert 到 `bi_index.sqlite`，admin 后台聚合从 JSONL 全扫描升级为 SQL group by；CLI `python -m server.bi_index reindex` 支持全量重建；Prometheus 新增 `pipeline_requests_total` / `skill_calls_total` / `node_latency_seconds_bucket` / `clarifications_total` 4 个业务维度指标，单测断言 skill_name label 集合受控于 SKILL_REGISTRY；日志按天轮转 `query_trace.YYYY-MM-DD.jsonl`（北京时间）+ legacy 单文件 fallback + CLI `python -m server.logger cleanup --keep-days 30`；告警关联 trace_id：alerter 维护 `_recent_failure_traces` FIFO buffer（5 个），LLM 调用失败自动 push，Bark/Telegram 通知正文渲染 `/admin/logs?trace_id=xxx` 链接；新增 ADR-029 / ADR-030 / 架构讨论文档；新增 `tests/test_log_rotation.py` 17 个测试 |
| 2026-06-13 | v0.4.5 职阶中文查询零命中修复 (hotfix) | 线上 trace c997876c 暴露：LLM 按预消化输出 className=「狂阶」中文，但 search_by_class.filter 直接与 servant.className=「berserker」英文做 lower() 比较永不命中；三层防御修复：A 防御层 search_by_class.filter 用 get_class_map() 反向查表中→英，B 显示层 translation.describe_filters 兼容 camelCase/snake_case 双 key + 英文反查中文显示（消除「职阶 = 」空白 bug），C 引导层 prompts.py 明确 className 指定时传中文 + skill description 补充中英文说明；新增 tests/test_search_by_class.py 11 例单元测试 |
| 2026-06-13 | v0.4.4 灵衣特性识别与反向查询修复 | 「灵衣」别名补全（"持有灵衣"/"有灵衣" → “灵衣持有者”）与 costume 换装语义边界明确（灵衣指 FGO trait，与角色界面换装无关）；反向特性查询数据投影补齐——详情/列表模式均投影「特性」字段（translate_traits 过滤性别/职阶/属性等元数据），支持“XX 从者是否有 YY 特性”类问题明确回答是/否；lookup_servant 新增中文职阶限定词识别（狂阶宫本武藏/宫本武藏（狂阶）等 19 个职阶词的前缀/括号后缀形式），避免已明确职阶仅名重名的从者误触多候选澄清；统一 FGO 术语“特性”（去除自造词“战斗特性”）；ADR-025 补充“未识别特性时的主动澄清”关联议题章节 |
| 2026-06-12 | v0.4.3 从者数据库深度升级 | 多宝具从者拆分识别（卫宫/BB迪拜/太空伊什塔尔/托勒密变身）；条件触发效果模型（回合结束/攻击后/延迟触发/中弹反击 等 17 种）；A/B/C/D 类乘区标签烘焙到效果条目；特攻目标特性反查索引（antiTraitIndex）；宝具数值双维度（npValues NP1-5 + ocValues OC1-5）完整保留，D 类宝具特攻按 OC 维度烘焙；玩家视角 function 过滤（剔除仅敌方生效条目）；条件触发常量外置 translations.json；多效果筛选 SSE 描述兼容 effects 数组；修复 obao 推理泄漏 / Agent XML 标签泄漏 / A 类乘区路由误判 / detail_mode 数值不全；新增伤害公式攻略 |
| 2026-06-10 | v0.4.2 全站视觉重构 | 主页/历史日志/管理后台/更新日志四个前端页面统一改造为 FGO 档案室风格（纸白+海军蓝+古金、直角硬阴影、Cinzel+思源宋体）；用户头像替换为芙芙形象；修复 PC 流式期间卡片单列跳变（assistant message-content flex:1 1 auto）+ 移动端长名卡片溢出（grid 子项 min-width:0）+ 响应式降级策略（minmax(280px,1fr) auto-fit，不够自动单列保证信息完整） |
| 2026-06-09 | v0.4.1 戴冠战攻略增强与监控告警 | 戴冠战攻略拆分为通用+职阶专项文档，检索增加职阶 tag 过滤避免跨职阶污染；监控告警 Bark 推送+分层告警+告警历史；技能 CD 字段修复 |
| 2026-06-04 | v0.4.0 技能 CD 查询与数据更新 | 新增技能冷却时间（CD）筛选维度，整合到统一效果搜索中支持 maxCd 参数；同步最新从者映射数据（svt_names 553→555，新增乌尔德等从者） |
| 2026-06-03 | v0.3.12 整合前端快捷入口 | 欢迎消息示例按钮替换为 4 个差异化案例（五星自充Caster/50%初始NP礼装/秩序女性从者/剑阶戴冠战攻略）；删除底部 preset bar 及相关 JS/CSS 逻辑，精简前端代码 ~350 行 |
| 2026-06-01 | v0.3.11 Mooncell 昵称自动同步 | 从 Mooncell Wiki 批量抓取 623 条从者社区昵称，昵称库从 56 条扩充至 600+；Overlay 合并机制（底层自动生成+手工覆盖）；冲突昵称保留多候选配合确认机制 |
| 2026-05-31 | v0.3.10 打赏支持与输入优化 | 新增爱发电/微信/支付宝打赏入口；修复全角字符搜索从者名称无法匹配；修复中文输入法回车误发送 |
| 2026-05-31 | v0.3.9 两阶段路由与稳定性提升 | 两阶段路由架构（ADR-024）：Stage 0 分类器 + Stage 1 参数提取，解决 Prompt 膨胀和误路由；队友效果筛选（ally targetType）；LLM 错误分类与差异化重试；路由重试与调试透明度；前端稳定性修复 |
| 2026-05-27 | v0.3.8 用户确认机制（Clarification） | 执行层反馈式 Clarification — 多候选/空结果/筛选空结果三场景触发选项确认；confirmation_id 精确直达避免死循环；前端 clarification 组件视觉重设计 |
| 2026-05-25 | v0.3.7 知识问答链路与查询精度提升 | A→B→C 三级知识问答链路（攻略文档 BM25 检索）；自充精确匹配/计算修正、技能效果完整展示、职阶别名识别、从者昵称扩展、日志页面样式修复 |
| 2026-05-13 | LLM 昵称识别 + 路由层修复 | 新增 `resolve_nickname` Skill（异步 LLM 识别 + LRU 缓存 + DB 校验），修复路由 Prompt 对疑似从者名称的处理（规则 16），扩充高频昵称映射（红A/红弓/弓凛/枪凛/狮子王等），完整异步 fallback 链集成 |
| 2026-05-12 | 职阶克制查询 + 空结果明示 | 新增 `search_by_class_advantage` Skill（基于 Atlas API 克制关系数据）；OneShot 结果为 0 时传递上下文给 Agent fallback，明确告知空结果+条件列表+放宽建议（Agent tokens 降低 85%） |
| 2026-05-11 | OneShot优先+Agent兜底混合路由 | 回滚 OneShot 路由为主路径，3 个 fallback 点位最小侵入接入 Agent 兜底；llm_client.py 双 SDK 统一封装（dashscope SDK + openai SDK），移除 httpx 手动调用 |
| 2026-05-09 | 使用说明弹窗 | 新增面向普通玩家的使用说明弹窗，首次访问自动弹出，支持可点击示例查询 |
| 2026-05-09 | 虚拟复合效果 | 新增 `damageBoost`（泛用增伤，442从者）和 `damageShield`（挡伤害，320从者）虚拟复合效果 + 路由规则 9 |
| 2026-05-09 | 统一效果搜索 Skill | 新增 `search_by_effect`，默认同时搜技能+宝具效果，修复天草四郎等宝具效果遗漏问题 |
| 2026-05-06 | Phase 5 完成 | P1（Filter Registry、知识配置分离、Chaldea 依赖边界、配置热更新、Trace Debug）+ P2（LLM Retry、前端 UX、异步日志、工程自动化 ruff + GitHub Actions CI） |
| 2026-05-06 | Thinking Steps SSE | 新增 SSE 流式端点，分阶段展示 AI 思考过程（解析→检索→生成），卡片先行渲染 |
| 2026-05-06 | Phase 5 Batch 2 - P0 | 完成数据入口单一化：extractor/np_charge_filter.py 从 191 行降至 52 行，复用 data_loader.py |
| 2026-05-06 | LLM API 迁移 | 从 Chat Completions API 迁移至 OpenAI Responses API（2025 推荐） |
| 2026-05-05 | Phase 5 Batch 1 | 完成 LLM Contract、Query Executor 回归测试、Schema Mirror 回归测试与真实 LLM JSON Schema smoke test |
| 2026-05-05 | Phase 5 启动 | 实现了全链路日志追踪（Logging）与数据预消化（Pre-digestion），补齐了宝具特效解析 |
| 2026-05-05 | Phase 4 完成 | 实现了 Two-Step RAG 架构（生成式 UI），分离了 LLM 总结文案与 UI 数据流 |
| 2026-05-05 | Phase 3 完成 | 实现了多语言映射、特性（Trait）匹配算法、宝具与配卡等从者深层属性过滤 |
| 2026-05-05 | Phase 2 完成 | 实现了 sync_chaldea.py 提取 5 个 Dart 文件的效果知识并与 LLM 集成 |
| 2026-05-05 | 架构升级 | 确立 Schema Mirror 策略，目标对标 Chaldea 全数据查询 |
| 2026-05-05 | AI Native v1 | 对话式查询上线（FastAPI + LLM 意图解析 + 从者卡片） |
| 2026-05-05 | Demo v1 完成 | 30% NP 自充筛选器 (Python + Web) |
| 2026-05-05 | 项目初始化 | 创建 OpenClaw 风格的项目骨架 |

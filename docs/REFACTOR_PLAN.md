# Laplace 整体重构计划（v0.6）

> 状态：进行中 · 最后更新：2026-11-28 · 决策依据：[ADR-033](adr/ADR-033-native-game-data-model.md) · [架构讨论稿](architecture-discussions/ADR-033-evidence-backed-fgo-agent.md)
>
> 本文是重构的唯一进度看板。每完成一个阶段，在此更新状态与验收结果。

## 目标

整体重构、一次上线，解决四个核心问题：

| # | 问题 | 重构后的状态 |
|---|---|---|
| 1 | 数据模型按效果拆分，查询 Skill 粒度过细，长期打补丁 | 数据对齐游戏原生结构；效果目录一处定义匹配、单位与中文名；少量通用工具替代按效果拆分的 Skill |
| 2 | 数据同步与攻略收集依赖人工 | Atlas / Chaldea / Mooncell 定时增量同步，变更检测 + 原子发布 + 失败回退；不再收集人工攻略 |
| 3 | 没有关卡与敌人数据 | 关卡、阶段、波次、敌人（HP、职阶、特性、技能、多段血条）、编队限制入库 |
| 4 | 缺少推荐与分析能力 | 候选生成 + NP/伤害计算器验算 + LLM 取舍与解释，覆盖配队推荐与分析类问答 |

## 每个阶段的完成标准（Definition of Done）

每个阶段都必须完成以下全部项目才算结束，**文档同步与代码同等重要**：

1. **代码与测试**：从 `develop` 拉分支开发；新增逻辑有单测；`ruff check`、`ruff format --check`、`pytest` 三步验证通过。
2. **架构图**：同步 `docs/architecture.html`（开发者）与 `docs/architecture.json`（Agent），版本号与最后更新日期一致。
3. **需求描述**：更新 `需求描述.md` 中「Phase 9 — 整体重构」对应条目的状态。
4. **更新日志**：在 `docs/CHANGELOG.md` 追加里程碑。面向玩家的 `demo/changelog-data.json` 在有玩家可见变化时按 AGENTS.md §14 生成（需 Laplace 确认文案），重构期间玩家无感知的阶段在此注明「无玩家可见变化」。
5. **自上而下审计与缺陷导向测试**（AGENTS.md §16 第 6–7 条）：更新 `docs/audits/` 调用关系表，补场景正反例与全量检查；`python -m server.gamedata audit` 的 hard 项为 0、gap 项不超过棘轮基线。
6. **记忆与决策**：更新 `MEMORY.md` 热层；产生新架构决策时新增或修订 ADR。
7. **本计划**：更新下方阶段状态、验收结果与下一步。
8. **合并**：合并到 `develop` 并推送。`develop → main` 与线上部署需 Laplace 明确授权。

## 阶段总览

| 阶段 | 内容 | 状态 |
|---|---|---|
| R0 | 技术审计与重构方案 | ✅ 完成 |
| R1 | 原生数据模型与效果目录（从者） | ✅ 完成 |
| R2 | 关卡与敌人数据 | ✅ 完成 |
| R3 | 从者与礼装数据补全（多形态版本、礼装、国服、中文名） | ✅ 完成 |
| R4 | 自动同步与运维（定时调度、Mooncell 增量、诊断告警、回退） | ✅ 完成（已在服务器运行） |
| R4.5 | 架构审计与缺陷导向测试 | ✅ 完成（首轮） |
| R5 | Agent 工具层（范围按审计扩大：L2 字段、L3 语义、属性筛选、跨区服、出处） | ⏭ 下一步 |
| R6 | 计算器与智能推荐（NP/伤害验算、配队推荐、分析问答） | ⏳ 待开始 |
| R7 | 评测体系（回放题集、指标、成本） | ⏳ 待开始 |
| R8 | 切换上线（下线旧数据层与旧 Skill、部署、发版说明） | ⏳ 待开始 |

## 阶段详情

### R0 · 技术审计与重构方案 ✅

- 产出：[架构讨论稿](architecture-discussions/ADR-033-evidence-backed-fgo-agent.md)（审计发现、Mooncell 评估、目标架构、岗位交集）。
- 结论：整体重构一次上线；第一步做效果目录原型。

### R1 · 原生数据模型与效果目录 ✅

- 产出：`server/gamedata/`（targets / model / ingest / catalog / store / query / snapshot），`knowledge/value_units.json`，`python -m server.gamedata build [--fetch]`。
- 验收（JP dataVer 2729）：475 名从者、6,142 个技能版本、13,915 条函数事实（574 条条件触发），未知作用对象 0；兰陵王强化前后与等级曲线正确；伊阿宋 `ptOther` 不计入自充；宝具充能 ≥50% 不再误收 30%；与旧库 3,619 个（效果, 从者）对逐项比对，差异均可解释。
- 文档同步：✅ 架构图 / 需求描述 / CHANGELOG / ADR-033 / MEMORY。玩家可见变化：无。

### R2 · 关卡与敌人数据 ✅

- 范围：
  - 从 Atlas `nice_war` 导入全部关卡元数据（战争、关卡、类型、阶段、推荐等级、开放时间）。
  - 按可运营配置（`server/config/quest_sync.json`）选择需要敌人明细的关卡（首批：冠位戴冠战全部职阶 + 自由关卡），逐阶段拉取 `nice/{region}/quest/{id}/{phase}`，本地按阶段缓存，只补拉缺失部分。
  - 事实库新增关卡、阶段、编队限制、场地特性、敌人（波次、职阶、属性、等级、HP、ATK、即死率、充能回合、特性、技能/宝具/被动引用、多段血条链）。
  - 通用查询：按名称/类型/战争查关卡，取某阶段的完整敌方配置与编队限制。
- 产出：`server/gamedata/quests.py`、`server/config/quest_sync.json`，事实库新增 `quest` / `quest_phase` / `quest_restriction` / `enemy` 表，查询 `find_quests` / `get_quest_phase`；阶段明细缓存于 `server/data/raw/{region}_quests/`。
- 验收（JP dataVer 2729：16,080 个关卡元数据、1,191 个关卡阶段明细（冠位戴冠战 185 + 自由关卡 1,006）、8,756 个敌方单位、76 个多段血条敌人，未解析的血条引用 0，缺失阶段 0；剑阶冠位解放战解析出「仅限 Saber 编成」与 306,200 → 443,990 两段血条，认定战额外有冠位从者固定出击与四段血条；重复同步只补拉缺失阶段（第二次 0 次请求），两次构建内容哈希一致）。
- 已知限制：编队限制与特性仍为 ID（中文化在 R5 工具层完成）；敌人技能/宝具只存引用，效果解析在 R6 计算器中完成；场地特性与关卡中文名待 R4 接入 Mooncell。
- 文档同步：✅ 架构图 / 需求描述 / CHANGELOG / MEMORY / 本计划。玩家可见变化：无。

### R3 · 从者与礼装数据补全 ✅

- 产出：
  - 礼装：导入 `nice_equip`，实体类型 `ce`、来源 `equip`，满破 / 未满破为独立技能版本；查询参数 `kind`。
  - 版本维度：`limit_count`（从者灵基 0–4、礼装 0 未满破 / 4 满破）先过滤解锁条件，再按 priority 取强化前/后。
  - 查询预设 `server/config/effect_query_presets.json`：「自充 / 群充 / 他充 / 初始NP」带受益者、合计方式与实体类型，优先于同义词，显式参数优先于预设。
  - 中文名：优先国服官方名（Atlas CN `basic_servant` / `basic_equip`，按游戏 ID），其次 `mappings.json`。
  - 国服独立快照：`python -m server.gamedata build --region CN [--fetch]` 生成 `gamedata_CN.sqlite`；国服关卡缺 `phasesWithEnemies` 时按「全部阶段 − 无战斗阶段」推算。
  - 条件触发最多展开 3 层（快照拉取与导入同步递归）；`avoidFunctionExecuteSelf` 在 overlay 中补 buffTypes 后可匹配。
- 验收（日服 475 名从者 + 2,721 张礼装（11,012 个技能版本、22,201 条函数事实、734 条条件触发，其中 3 条为多层），无法匹配的效果 0；万华镜满破 100% / 未满破 80%；初始 NP ≥50% 礼装 120 张，覆盖旧库全部 114 张（新增 6 张为新快照礼装）；「自充」预设与显式参数结果一致（≥50% 共 152 名）；从者缺中文名 9 名、礼装 210 张（日服新内容，R4 由 Mooncell 补齐）。国服独立构建 447 名从者、2,522 张礼装、15,329 个关卡（中文名完整））。
- 发现：Atlas 国服关卡只有结构与编队限制，**没有敌人明细**；查询国服关卡敌人时明确提示「该区服数据未提供敌人明细」，R6 计划用同 ID 的日服敌人数据并标注区服来源。
- 遗留：战斗中切换形态 / 宝具（梅柳齐娜、太空伊什塔尔等 `svtChange`）属于战斗状态变化，交给 R6 计算器处理；JP-only 新内容中文名交给 R4 Mooncell 同步。
- 文档同步：✅ 架构图 / 需求描述 / CHANGELOG / ADR-033 / MEMORY / 本计划。玩家可见变化：无。

### R4 · 自动同步与运维 ✅

- 决定：使用线上服务器宿主机 cron（Laplace 确认），独立一次性容器运行同步，不影响线上服务。
- 产出：
  - `server/gamedata/builder.py`（构建流程）、`sync.py`（`python -m server.gamedata sync`：文件锁、逐区服构建、对比上一版诊断、状态文件 `gamedata_sync_status.json`、Bark/Telegram 告警 WARNING / CRITICAL / RECOVERY）。
  - `server/gamedata/mooncell.py`：Mooncell「英灵图鉴/数据」「礼装图鉴/数据」两张汇总页（2 次请求覆盖全部条目），按修订号缓存，记录 pageid / revid / 许可；中文名优先级 国服官方 > Mooncell > mappings；社区昵称入 `entity_alias` 表。
  - 解析器版本 `PARSER_VERSION` 变化时强制重建；Mooncell 不可用时沿用缓存并告警。
  - 部署套件 `deploy/gamedata-sync/`（`run.sh` 内存上限 1600 MB、flock；cron 每 6 小时；logrotate；安装说明）。
- 验收（本地实测：JP / CN 两区服无变化时一次同步约 5 秒、只请求 Atlas `info.json` 与 Mooncell 修订号；解析器版本升级自动触发重建；Mooncell 补齐后日服从者中文名 475/475 全部覆盖，礼装缺中文名 176 张（Mooncell 亦未翻译），收录社区昵称 665 条；单区服构建峰值内存约 1.1 GB）。
- 调整：Mooncell 采用汇总页 + 修订号检测，比 RecentChanges 逐页增量更简单可靠；Chaldea Schema Mirror 仍在开发机同步并随代码提交（知识文件版本化），未知枚举由构建诊断发现；关卡编队条件中文化改在 R5 工具层用特性名映射完成。
- 线上现状（2026-11-28 只读检查）：线上旧数据（`servants_db.json`）最后构建于 2026-07-04，root 无定时任务。经授权已用旧链路 `data_loader` 刷新旧数据（从者 458 → 475，国服活动 1,889 → 2,246，检索索引 6,645 → 7,559；旧 Atlas CN 缓存无过期机制，清缓存后重建）并重启 `laplace` 容器，健康检查 200；刷新前数据备份于 `/opt/laplace/server/data/backup-20261128/`。
- 上线：2026-11-28 已在线上服务器安装（Laplace 授权）：`/opt/laplace-sync` 检出 develop@ad50969，镜像 `laplace-gamedata-sync:latest`，`/etc/cron.d/laplace-gamedata-sync` 每 6 小时运行；首次同步约 4.5 分钟、容器内存峰值约 450 MB，JP / CN 统计与本地构建一致、无诊断问题；无变化时一次约 15 秒；磁盘占用约 400 MB。
- 文档同步：✅ 架构图 / 需求描述 / CHANGELOG / ADR-033 / MEMORY / README / 本计划。玩家可见变化：无（新数据层尚未接入对话）。

### R4.5 · 架构审计与缺陷导向测试 ✅

- 起因：「介绍下千子村正」一个问题暴露 7 类缺陷，单个案例不足以证明模型充分。
- 产出：[审计报告](audits/2026-11-28-v06-architecture-audit.md)（16 类问题自上而下调用关系、12 类缺陷类别、场景 × 缺陷正反例矩阵）；审计 CLI `python -m server.gamedata audit`、棘轮基线 `tests/fixtures/gamedata_audit_baseline.json`、不变量测试 `tests/test_gamedata_invariants.py`；日服扫描：效果目录未识别的玩家可见函数 1,896（去附加技能约 950，含眩晕 / 封技 / 封宝具 / 减充能）、同函数多标签 536、无中文名特性 23、技能宝具名非中文 5,958、详情字段缺 9 类、回合次数未成字段 12,615、别名冲突 3；hard 项（未声明作用对象、无法匹配效果）均为 0；自上而下审计 16 类问题，发现遗漏调用关系：属性筛选、职阶克制、跨区服、素材、魔术礼装、伤害计算输入、出处输出、链路 B 迁移决策。
- 决策：[ADR-035](adr/ADR-035-v06-layered-architecture.md) 正式分层；AGENTS.md §17 分层修复纪律；§16 新增审计与缺陷导向测试门禁；`get_entity` 默认满级并写明条件。
- 文档同步：✅ 架构图 / 需求描述 / CHANGELOG / ADR / MEMORY / 本计划。玩家可见变化：无。

### R5 · Agent 工具层

- 分层与问题归属讨论：[ADR-035 讨论稿](architecture-discussions/ADR-035-v06-layered-architecture.html)（L0–L7 分层、千子村正问题逐条归层、`get_entity` 范围与 R5 顺序）。

- 通用工具：`find_entities`、`get_entity`、`get_quest`、`compare_entities` 等，带 Pydantic 参数契约，替代 19 个按维度拆分的查询 Skill。
- 路由与契约：分类器保留，参数提取改为工具调用；澄清机制复用。
- 回答证据化：结论附技能版本、等级、原始值与来源；中文化在工具结果层完成（前端零技术术语）。
- 前端卡片与 SSE 改读新数据层投影。
- 审计带来的范围（按根因层，先下后上）：
  - L2：ATK/HP、配卡、属性、特性（含条件特性）、NP 获取率、产星率、Hit 分布、技能冷却、Buff 回合 / 次数（D7、D8）；技能 / 宝具国服中文名按 ID 关联（D6b）。
  - L3：效果目录覆盖全部玩家可见函数（以 Chaldea 枚举译名兜底，D1）；效果关系（主效果 / 修饰属性 / 泛化—特化，D2）；数值语义（百分比 / 颗数 / HP / 引用 / 无，D4）；别名冲突改为澄清（D11）；编队限制语义（D13a）；特性名补源（D5）。
  - L4：`get_entity`（默认满级并写明条件）、属性筛选工具（Q3）、职阶克制（Q4）、跨区服查询（Q14）、结果携带出处与数据版本（Q16）、输出不得含 ID / 英文枚举的扫描测试。
  - 验收：审计报告第四节 S1–S3、S7 正反例全部通过。
- 决策（2026-11-28，Laplace）：链路 B 迁入新数据层，在重构期间完成。
- 进展：
  - ✅ 服务器同步已更新：2026-11-28 18:00 经授权更新服务器同步至 develop@0e1a4ec（含 R5.1 内容域），手动同步约 80 秒、容器内存采样峰值约 810 MB，JP / CN 均 updated 且无诊断问题；线上 `laplace` 容器未变动，健康检查 200。
  - ✅ R5.1 内容域迁入：`server/gamedata/content.py`（战争、活动、兑换商店、卡池 UP、道具、从者素材需求、关卡掉落）与 `content_query.py`（`find_events` `get_event_shop` `find_gachas` `find_items` `item_usage` `drop_locations` `materials_for`）；关卡补体力消耗与 `after_clear`。日服 1,519 个活动、4,342 个卡池、1,989 种道具、17,892 条素材需求、13,334 条掉落统计；国服 2,246 个活动、3,216 个卡池、1,871 种道具、16,875 条素材需求、12,557 条掉落（借用日服统计并标注来源）；构建峰值内存约 1.16 GB（活动等导出逐个加载释放）；实测：国服当前活动与兑换商店、千子村正 4 期 UP 卡池、凤凰羽毛需求与常驻刷取地点、千子村正满练度 QP 167,600,000（与五星 QP 表手算一致）。审计中新发现并已在根因层修复：一次性关卡（通关即关闭）被当作刷取地点（L2 补 `after_clear`，L4 默认只推荐可反复挑战的关卡）；章节名占位值「-」被当作名称（L2 显示名规则，D16 锁定为 0）。
  - ✅ R5.2 L2 详情字段：`entity_detail`（ATK/HP、等级上限、Cost、配卡、属性、性别、常驻特性、条件附加特性、产星、即死率、Hit 分布）；技能冷却；宝具卡色 / 范围 / Hit 分布 / NP 获取率 / 等级 / 类型；函数事实每级回合与次数矩阵；条件触发生效窗口；技能、宝具、道具按 ID 关联国服官方中文名（同步改为先国服后日服）。审计：详情字段缺失 9 类 → 0（D7）、回合 / 次数未成字段 12,615 → 0（D8）、技能 / 宝具无中文名 5,958 → 252（D6b，余为国服未实装）、道具名非中文 1,671 → 104（D18）；千子村正核对：ATK 11,373 / HP 14,680、配卡 QAABB、冷却 7→5 / 8→6 / 8→6、宝具「无元剑制」A+ / EX 全体、活动期间附加特性 2844 与常驻特性分开、焰 EX 出卡后充能 10% 生效窗口 3 回合。
  - ✅ 服务器同步更新：2026-11-28 经授权将服务器同步更新至 develop@1021a10（R5.2），先国服后日服，约 33 秒，均 updated 无诊断问题；线上 `laplace` 健康检查 200。
  - ✅ R5.3 L3 语义层：`knowledge/enum_names.json`（`sync_chaldea.py` 从 chaldea-data 枚举提取中文名）；`config/effect_semantics.json`（v0.6 新增精选效果：眩晕 / 魅惑 / 石化 / 束缚 / 睡眠 / 行动不能 / 封技 / 封宝具 / 减充能 / EX 卡提升；数值字段与类型；修饰 / 细分关系；命名模板；一词多义澄清；卡色与编队限制补充译名）；效果目录新增 `buff_vals_contains` 规则、原生兜底效果、`value_of` / `statements`；`naming.py` 命名规则（特性、枚举、卡色，不输出 ID）；构建判断纳入效果配置指纹，附加统计持久化。审计：未识别的可见函数 1,896 → 29（余为纯展示类函数）、多标签未归并 → 0、特性无中文名 23 → 14、一词多义未声明 3 → 0、编队限制类型无中文名 → 0；实测（国服库）：「眩晕」46 名与「魅惑」22 名互不包含，「行动不能」统称 75 名；「产星」返回两个候选请玩家澄清；齐格飞宝具特攻取 Correction 得 150%；千子村正宝具归并为「无视防御的宝具倍率」，解除状态按特性命名为「解除攻击强化状态」；「封技」40 名、「减充能」52 名。
  - ✅ 服务器同步更新：2026-11-28 经授权将服务器同步更新至 develop@e1e5ce5（R5.3），约 33 秒，JP / CN 均 updated 无诊断问题，配置指纹与效果标签数与本地一致；线上 `laplace` 健康检查 200。
  - ✅ R5.4 L4 工具：`server/gamedata/entity_view.py`——`resolve_entity`（ID / 图鉴编号 / 中文名 / 昵称，歧义带职阶候选）、`get_entity`（全中文详情投影，默认满级并写明条件，修饰并入主效果、触发效果挂在子效果下、注明来源）、`filter_entities`（职阶 / 稀有度 / 宝具卡色与范围 / 属性 / 性别 / 特性，接受中文）、`region_presence`（跨区服实装）；`naming.py` 增加职阶、作用对象、触发时机、特性反查。千子村正验收：冷却 5 / 6 / 6 回合、宝具「无元剑制」Arts 全体 EX（强化后，另有强化前版本）、「无视防御的宝具伤害 600%（宝具等级1→5：600%→900%）」、「解除攻击强化状态」、出卡后充能 10%（通常攻击后发动，3 回合内）、职阶技能 4 个（含「对王特攻 20%」）、附加技能 5 个、条件与来源写明，输出无 ID / 英文技能名；边界：万华镜「满破版本；另有未满破版本」、同名从者带职阶区分、「女武神」4 个候选、「剑阶五星光炮蓝卡」4 名、炸药利休日服有国服无。实施中发现并修复：`ptOneOther` 语义声明与 Chaldea「除选择的己方单体以外的己方全体」相反（L3 修正 + 新增 hard 审计 D20）、触发时机被单列为效果、礼装版本误称「强化」、同名对象无法区分。
  - ⏳ R5 末尾：Chaldea 分享链接解析（ADR-036 方案 B）——玩家贴 `?data=` 链接，本地解码 `BattleShareData`，用中文讲解编队、礼装、练度与每回合操作，检查与玩家持有 / 关卡编队限制是否冲突，附「在 Chaldea Laplace 中打开」；不请求 Chaldea 服务器。
  - ✅ 已决策：[ADR-037](adr/ADR-037-query-ir.md) 自研受约束 Query IR（中文字段）+ 确定性编译到 L4，替代旧链路「大模型选 Skill + 原始枚举参数」；预留实体引用、效果分组、适用性结果；MCP 开放待定（[讨论稿第八节](architecture-discussions/ADR-037-question-to-query-ir.md)）。
  - ⏳ 下一步：R5.5 Query IR 与编译器→ R5.6 L6 接入（替换旧查询 Skill 与链路 B、澄清与多轮）（D1、D2、D4、D11）→ L4 `get_entity` 等 → L6 接入（含把链路 B 切到内容域查询）。

### R6 · 计算器与智能推荐

- [ADR-036](architecture-discussions/ADR-036-team-search-from-chaldea.md) 检索式配队推荐：Chaldea 队伍接口仅服务官方客户端，暂不申请授权，按关卡搜索暂缓；分享链接解析已排入 R5 末尾。

- 路线（[ADR-034](adr/ADR-034-calculator-independent-with-chaldea-laplace-oracle.md)）：Python 独立实现所需子集，不复制 chaldea-laplace（AGPL-3.0）源码；以其测试场景与期望数值作黄金样本对照；推荐结果附「在 Chaldea Laplace 中打开」复核链接。
- NP 计算：首回合 NP、充能来源（技能/礼装/宝具/被动/触发）、受益者与等级约束。
- 伤害计算：按 AGENTS.md 伤害公式实现 A/B/C/D 乘区，结合敌人 HP 与多段血条判断能否击破。
- 配队推荐：候选生成（关卡限制、持有/禁用、借用）→ 计算器验算 → LLM 取舍与解释；跨轮替换只重算受影响部分。
- 分析问答：「为什么推荐 X」「X 和 Y 谁更适合这关」「缺了 Z 用谁替代」。
- 验收：chaldea-laplace 黄金样本（首批关卡 `9300040603` 系列）数值一致；生成的分享链接可在 chaldea-laplace 网页版正确导入编队。

### R7 · 评测体系

- 100 道可回放任务（从者/礼装 30、活动事实 20、关卡资料 20、配队 30），开发集与盲测集隔离。
- 指标：硬约束违规率、配队合法率、必要证据覆盖、P95 延迟、每次合格回答成本；数据运维指标（自动通过率、人工介入分钟数、来源陈旧时长）。

### R8 · 切换上线

- 合并 `config/effect_semantics.json` 的新增效果到 `effect_overrides.json`（当前仅新数据层读取，避免旧链路误用），并修订 AGENTS.md §5（按维度拆分 Skill）与 §6.5（overlay 唯一入口）。

- 下线 `servants_db.json`、`data_loader.py` 中旧烘焙逻辑、按效果拆分的查询 Skill 与对应 Prompt 规则。
- Docker / entrypoint 改为构建事实库；部署前回放评测通过。
- 生成玩家可见的 v0.6 更新日志（`demo/changelog-data.json`，需 Laplace 确认）。
- `develop → main` 合并与线上部署需 Laplace 明确授权。

## 当前进展与下一步

- 已完成：R0–R4（R4 已在服务器运行）、R4.5 首轮审计、R5.1 内容域迁入。
- 下一步：R5，先补 L2 字段与 L3 语义（审计 D1–D8），再实现 `get_entity` 等工具，最后接入对话链路。

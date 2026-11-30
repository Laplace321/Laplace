# Laplace

> AI Native 对话式 FGO 数据助手 —— 用自然语言查询 Fate/Grand Order 游戏数据

## 项目简介

Laplace 利用大语言模型（LLM）的意图识别能力，将传统的 FGO 工具软件转化为**对话式智能助手**。用户无需学习复杂的筛选 UI，只需用自然语言提问，即可获得精确、带依据的游戏数据与计算结果。

**Old Way**: 打开 App → 选择从者列表 → 点击筛选 → 勾选各种条件组合 → 再去另一个工具算伤害、查配队

**Laplace**: 输入「村正双斯卡蒂首回合能开宝具吗」「冠位戴冠战剑阶怎么配队」→ 直接给出结论、计算依据与每回合操作

v1.0 的核心设计：大模型只负责把问题写成**中文字段的结构化查询（Query IR）**，由程序在分层的游戏事实库上确定性地执行与计算，回答只引用计算结果（ADR-033 / ADR-035 / ADR-037）。完整架构见 [`docs/architecture.html`](docs/architecture.html)。近期排期、玩家反馈和验收见 [项目管理](docs/PROJECT_MANAGEMENT.md)。

## 功能特性

- [x] **从者 / 礼装查询** — 详情（默认满级并写明条件）、按效果 / 职阶 / 属性 / 特性 / 宝具筛选、对比；国服与日服数据，日服独有内容也能查
- [x] **活动 / 卡池 / 素材** — 当前活动、UP 卡池、素材掉落与刷取效率、练度所需素材与 QP
- [x] **关卡与敌人** — 关卡敌人配置与血量；活动名 / 简称、「冠位戴冠战狂阶最终本」等说法直接识别
- [x] **计算器** — 宝具伤害（A/B/C/D 乘区，与 Chaldea 样本一致）与逐波击破、首回合 NP、NP 回收、3T 模拟验证、羁绊与最大羁绊配队；职阶星图（默认不满树）/ 冠位强化盘 / 戴冠战试炼计入
- [x] **配队推荐** — 冠位戴冠战与活动最终本的 Chaldea 共享队伍（每关前 30 支，可指定必须用 / 不用某从者）
- [x] **Chaldea 分享链接讲解** — 本地解码，按回合讲解并核对首回合 NP
- [x] **攻略问答** — 戴冠战攻略与机制的 BM25 文档检索
- [x] **多轮追问与澄清** — 「满树呢」「换成 5 宝呢」在上一轮查询上修改；同名从者先追问
- [x] **数据自动同步** — Atlas / Mooncell 每日检测变化、构建、诊断与告警，失败保留上一版
- [x] **工程基础** — 自研图引擎、全链路 trace_id、BI 索引、多供应商 LLM 降级、监控告警、管理后台

## 技术栈

| 类别 | 技术 |
| :--- | :--- |
| 前端 | HTML / Vanilla CSS / Vanilla JS（SSE 流式）|
| 后端 | Python 3.12 / FastAPI / Uvicorn / SSE / BM25 |
| 图引擎 | 自研 StateGraph（零外部依赖，DAG + 流式 + Checkpointer）|
| 事实库 | SQLite（`server/data/gamedata_{CN,JP}.sqlite`，由同步服务构建）|
| 状态存储 | InMemoryCheckpointer + SqliteCheckpointer（WAL 模式 + 30 分钟 TTL）|
| LLM | 多供应商适配：OpenAI / Obao / Dashscope |
| 数据源 | Atlas Academy API（游戏数据）+ Chaldea（领域知识、共享队伍）+ Mooncell Wiki（中文名与昵称） |

## 快速开始

### 环境要求

- Python 3.12+

### 安装与启动

```bash
# 1. 创建虚拟环境并激活
python3 -m venv .venv
source .venv/bin/activate

# 2. 安装依赖
pip install -r server/requirements.txt

# 3. (可选) 安装开发依赖 — 如需运行 lint/test
pip install -e ".[dev]"

# 4. 配置 API Key
cp .env.example .env
# 编辑 .env 填入你的模型 API 密钥

# 5. 构建事实库（首次运行必需；从 Atlas Academy / Mooncell 拉取并构建国服、日服事实库，约 5–10 分钟）
python -m server.gamedata build --region CN --fetch
python -m server.gamedata build --region JP --fetch

# 6. 启动 FastAPI 服务端
python3 -m uvicorn server.main:app --reload

# 7. 打开前端界面
# 在浏览器中直接打开 demo/index.html 即可使用
```

> **部署 vs 开发**：纯部署只需步骤 1-2-4-5-6（`requirements.txt` 包含运行所需的全部依赖）。步骤 3 安装的 ruff + pytest 仅用于本地开发和代码检查。步骤 5 生成 `server/data/gamedata_{CN,JP}.sqlite` 事实库（不纳入 git 版本控制）；配队推荐所需的共享队伍数据包 `server/data/shared_teams.sqlite` 按 [`docs/sop/chaldea-shared-teams.md`](docs/sop/chaldea-shared-teams.md) 收集构建。

### 知识库与数据同步

系统包含一个独立的数据刷新管线：

```bash
source .venv/bin/activate

# 1. 解析 Chaldea 源码生成枚举与效果知识库 (Effect Schema)
python3 server/sync_chaldea.py

```

**事实库（v1.0 唯一数据层，ADR-033 / ADR-035）**：

```bash
python -m server.gamedata build --fetch          # 检测 Atlas / Mooncell 变化并构建日服事实库
python -m server.gamedata build --region CN --fetch
python -m server.gamedata sync --no-alert        # 定时同步入口（锁 + 诊断 + 状态文件 + 告警）
```

服务器定时同步部署见 [`deploy/gamedata-sync/README.md`](deploy/gamedata-sync/README.md)；配队预算的本机计算与发布见 [`deploy/farm-plans/README.md`](deploy/farm-plans/README.md)；本地「类线上」验证环境见 [`deploy/local/README.md`](deploy/local/README.md)；中文名与社区昵称部分来自 [Mooncell](https://fgo.wiki/)（CC BY-NC-SA 4.0）。

**Chaldea 依赖说明**：
- `chaldea-center/chaldea` **不是 runtime 强依赖**，仅在运行 `sync_chaldea.py` 更新领域知识时需要。
- 普通运行只依赖已生成的 `server/knowledge/*.json` 与 `server/data/gamedata_{CN,JP}.sqlite`。
- 运行 `sync_chaldea.py` 时，脚本会**自动管理** Chaldea 源码：
  - 不存在 → 自动 `git clone --depth 1`（浅克隆节省磁盘）
  - 已存在 → 自动 `git pull` 更新到最新
- 支持通过 `CHALDEA_SRC_PATH` 环境变量指定自定义源码路径：
  ```bash
  export CHALDEA_SRC_PATH=/path/to/your/chaldea
  python3 server/sync_chaldea.py
  ```

**Effect Schema Overlay 机制**：
- `sync_chaldea.py` 只生成 `server/knowledge/effect_schema.json`（纯净的 Chaldea 领域知识），每次同步会**整体覆盖**此文件。
- 手工业务扩展（如虚拟复合效果 `damageBoost`/`damageShield`、翻译修正）存放在 `server/config/effect_overrides.json`，**不会被 sync 覆盖**。
- 系统在 runtime 自动将两层数据合并（overlay 同名效果优先覆盖），无需手动干预。
- 新增虚拟复合效果时，只需编辑 `server/config/effect_overrides.json`，无需修改代码。

### 代码检查与测试

```bash
source .venv/bin/activate

# 代码检查（需先安装开发依赖：pip install -e ".[dev]"）
ruff check server/ tests/ extractor/    # lint 检查
ruff format --check server/ tests/      # 格式检查（仅检查，不修改）
ruff format server/ tests/              # 自动格式化

# 默认回归测试（不访问网络、不调用 LLM）
python -m pytest

# 编译检查
python -m compileall -q server extractor

# 真实 LLM JSON Schema smoke test（会消耗少量 quota）
RUN_LIVE_LLM_TESTS=1 python -m pytest tests/test_llm_client_live.py -s
```

当前 LLM smoke test 会输出本次 `json_mode=True` 的实际路径：`json_schema` 表示网关原生支持 `response_format/json_schema`，`text_fallback` 表示自动降级到普通 JSON 文本解析后成功。

> **CI 自动化**：每次 push 到 main 或提交 PR，GitHub Actions 会自动运行 ruff check + pytest。结果可在仓库的 [Actions](../../actions) 页面查看。

### 环境变量配置

复制 `.env.example` 为 `.env` 并填入真实密钥：

```bash
cp .env.example .env
```

#### LLM 多提供商配置

支持配置多个 LLM 提供商，按优先级自动降级。降级策略为两层：同提供商内按模型列表顺序降级，全部失败后切换下一个提供商。

```bash
# 提供商降级链（按优先级排列，逗号分隔）
LLM_PROVIDERS=obao,openai

# 每个提供商的配置（命名约定：LLM_{NAME}_URL / LLM_{NAME}_KEY / LLM_{NAME}_MODELS）
LLM_OBAO_URL=https://api.obao.cloud/v1
LLM_OBAO_KEY=your-obao-api-key
LLM_OBAO_MODELS=claude-sonnet-4-6,Deepseek-V4-Flash,gpt-5.4

LLM_OPENAI_URL=https://api.openai.com/v1
LLM_OPENAI_KEY=your-openai-api-key
LLM_OPENAI_MODELS=gpt-4o,gpt-4o-mini
```

上例的降级链为：`obao/claude-sonnet` → `obao/Deepseek` → `obao/gpt-5.4` → `openai/gpt-4o` → `openai/gpt-4o-mini`。

> **向后兼容**：未配置 `LLM_PROVIDERS` 时，自动回退旧变量 `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` / `LLM_FALLBACK_MODELS`，零迁移成本。

#### 其他环境变量

| 变量 | 说明 | 默认值 |
| :--- | :--- | :--- |
| `CORS_ORIGINS` | CORS 白名单（逗号分隔） | `http://localhost:8000,http://127.0.0.1:8000` |
| `RATE_LIMIT_PER_MINUTE` | 单 IP 每分钟最大请求数 | `10` |
| `RATE_LIMIT_GLOBAL_PER_MINUTE` | 全站每分钟最大请求数（0=不限） | `100` |
| `CHALDEA_SRC_PATH` | Chaldea 源码路径（仅 sync 时使用） | `chaldea-center/chaldea` |
| `ADMIN_PASSWORD_HASH` | 管理员密码 SHA256 哈希（后台登录） | （空，未设置时不可登录） |
| `CONTAINER_NAME` | Docker 容器名称（后台重启功能） | `laplace` |
| `BARK_URL` | Bark 推送 URL（iOS 告警主通道） | （空，不启用 Bark） |
| `TELEGRAM_BOT_TOKEN` | Telegram Bot Token（告警备选通道） | （空） |
| `TELEGRAM_CHAT_ID` | Telegram Chat ID（告警接收者） | （空） |
| `ALERT_CONSECUTIVE_THRESHOLD` | 连续失败触发告警阈值 | `5` |
| `MONITOR_PROBE_INTERVAL` | LLM 健康探测间隔（秒，0=禁用） | 代码内默认 |

> **开发机提示**：开发机本地 `.env` **不应该包含真实的** `BARK_URL` / `TELEGRAM_*`，否则本机跑测试/启动 server 时会向运维通道误发告警。这三个凭据应只在生产/部署侧的 `.env` 中设置。

> **本地开发提示**：如果在其他设备上测试时 uvicorn 绑定了非默认地址（如 `http://192.168.x.x:8000`），需要将该地址添加到 `CORS_ORIGINS` 中，否则浏览器会因 CORS 策略拦截请求。示例：
> ```bash
> CORS_ORIGINS=http://localhost:8000,http://127.0.0.1:8000,http://192.168.1.100:8000
> ```

### Docker 部署

适用于将 Laplace 部署到云服务器供其他玩家使用。

```bash
# 1. 构建镜像（BUILD_VERSION 用于自动检测数据是否需要重建）
docker build --build-arg BUILD_VERSION=$(git rev-parse --short HEAD) -t laplace:latest .

# 2. 准备 .env 文件（填入 LLM API Key 等配置）
cp .env.example .env
# 编辑 .env 填入真实密钥

# 3. 启动容器
docker run -d \
  --name laplace \
  --env-file .env \
  -p 8000:8000 \
  -v laplace-logs:/app/server/logs \
  --restart unless-stopped \
  laplace
```

容器启动不构建数据（v1.0）：事实库由同步服务（`python -m server.gamedata sync`，见 [`deploy/gamedata-sync/README.md`](deploy/gamedata-sync/README.md)）构建并原子替换到挂载的 `server/data/`；缺少事实库时启动日志会提示，数据问题回复「暂不可用」。

**常用操作**：

```bash
# 查看日志
docker logs -f laplace

# 更新部署（拉取最新代码后）
docker build --build-arg BUILD_VERSION=$(git rev-parse --short HEAD) -t laplace:latest . && docker rm -f laplace && docker run -d --name laplace --env-file .env -p 8000:8000 -v laplace-logs:/app/server/logs -v $(pwd)/.env:/app/.env:ro --restart unless-stopped laplace:latest
```

**Nginx 反向代理**：生产环境建议在容器前加 Nginx 处理 SSL 和静态文件托管。参考配置见 `deploy/nginx.conf`。注意以下关键配置：
- SSE 流式响应需要 `proxy_buffering off`
- `/admin` 路径必须代理到后端（admin 后台页面和 API 由 FastAPI 统一托管）
- `/api/` 路径代理到后端（业务 API）
- 完整部署脚本参考 `deploy/deploy.example.sh`

**管理后台**：Laplace 提供了 admin 管理后台（`/admin/`），支持环境变量编辑、配置文件管理、日志查看等功能。使用前需在 `.env` 中配置 `ADMIN_PASSWORD_HASH`（SHA256 哈希值）。生成方式：
```bash
echo -n "your-password" | sha256sum | awk '{print $1}'
```

> **Docker 环境变量补充**：除 `.env` 中的变量外，容器还支持以下额外变量：
>
> | 变量 | 说明 | 默认值 |
> | :--- | :--- | :--- |
> | `UVICORN_WORKERS` | uvicorn worker 进程数 | `1` |

## 项目结构

```
Laplace/
├── README.md / PRODUCT.md / 需求描述.md
├── SOUL.md / AGENTS.md / USER.md / MEMORY.md   # AI 系统级 Prompt、工作规范与记忆
├── docs/
│   ├── architecture.html / architecture.json   # 技术架构文档（v1.0）
│   ├── REFACTOR_PLAN.md / CHANGELOG.md         # 重构进度与里程碑
│   ├── adr/ + architecture-discussions/        # 架构决策记录
│   ├── audits/ / sop/ / release/               # 审计与核对报告、SOP、发版草稿
├── demo/                   # Web 前端（SSE 流式对话、更新日志页）
├── admin/                  # 管理后台静态资源
├── deploy/                 # nginx、线上同步服务、本地类线上环境、配队预算（1.x）
├── server/
│   ├── main.py             # FastAPI 入口（CORS / 限流 / 路由 / SSE）
│   ├── pipeline.py         # 对话图：分类 → 查询中间语言 / 分享链接 / 攻略检索 → 生成 / 澄清
│   ├── edges.py            # 条件边路由
│   ├── graph/              # 自研图引擎、会话检查点、节点结果类型
│   ├── nodes/              # classify / query_ir / share_link / guide / clarify / fallback / generate
│   ├── prompts.py          # 分类、查询规划、回答生成 Prompt
│   ├── schemas.py          # 分类器结构化输出契约
│   ├── gamedata/           # L1 同步 · L2 事实 · L3 语义 · L4 工具（事实库、查询中间语言、分享链接、共享队伍）
│   ├── calc/               # L5 计算（羁绊、NP、伤害、3T 模拟、星图 / 冠位强化盘、配队）
│   ├── llm/                # 模型适配器与降级调度
│   ├── guide_retriever.py  # 攻略 BM25 检索
│   ├── sync_chaldea.py     # 从 Chaldea 源码同步领域知识（build-time）
│   ├── logger.py / bi_index.py / monitor/      # 追踪日志、BI 索引、监控告警
│   ├── admin/ / userdata/  # 管理后台接口、Chaldea 用户数据导入（默认关闭）
│   ├── data/               # 事实库、共享队伍、攻略文档、原始快照（不进 git 的部分）
│   ├── config/             # 可运营配置（别名、术语、效果语义、收集范围等）
│   └── knowledge/          # Chaldea 派生知识（sync_chaldea.py 生成，禁止手改）
├── extractor/              # 独立工具脚本（Mooncell 昵称同步）
├── tests/                  # pytest 回归测试
└── chaldea-center/         # Chaldea 参考源码（可选，仅 sync_chaldea.py 需要）
```

**可选目录说明**：
- `chaldea-center/` — 仅在需要更新领域知识时存在，普通运行不需要
- `extractor/` — 独立的数据提取脚本集（如 Mooncell 昵称同步），不参与 runtime

## 如何新增能力

v1.0 不再按查询维度拆分 Skill。新增能力时先判断问题属于哪一层，**在根因层实现与修复**（AGENTS.md §17）：

| 需要 | 放在 | 说明 |
| :--- | :--- | :--- |
| 新的原始数据（字段、关卡明细、导出文件） | L1 `server/gamedata/snapshot.py` / `builder.py`，L2 `ingest.py` / `store.py` | 改解析器时递增 `store.PARSER_VERSION` |
| 效果含义、命名、玩家用语 | L3 `server/config/*.json`（效果语义、别名、术语）与 `catalog.py` / `naming.py` | 配置优先，禁止在 Prompt 里写特例 |
| 新的查询维度或参数 | L4 `server/gamedata/ir.py`（中文字段契约）+ `ir_exec.py`（执行） | 同步补 `tests/fixtures/query_ir_eval.json` 评测用例 |
| 新的计算 | L5 `server/calc/` | 附对照样本或不变量测试 |
| 路由与回答方式 | L6 `server/prompts.py`、`server/nodes/` | 分类规则、规划示例、生成原则 |

提交前按 AGENTS.md 执行 `ruff check` / `ruff format --check` / `pytest`。

## 支持项目

Laplace 是一个纯个人开源项目，不做商业化、不会收费。如果它帮到了你，可以考虑请作者喝杯咖啡，所有收入将用于 API 调用和服务器运行成本。

- **爱发电**：[https://afdian.com/a/laplace-fgo](https://afdian.com/a/laplace-fgo)
- **微信 / 支付宝**：扫描下方收款码

<p align="center">
  <img src="demo/微信收款码.JPG" alt="微信收款码" width="200">
  &nbsp;&nbsp;&nbsp;&nbsp;
  <img src="demo/支付宝收款码.JPG" alt="支付宝收款码" width="200">
</p>

## 合规声明

数据及部分领域逻辑源自开源项目 [Chaldea](https://github.com/chaldea-center/chaldea)，数据来源 [Atlas Academy](https://atlasacademy.io/)。

## License

CC-BY-NC-SA-4.0

# B 站反馈采集与日报

> 面向：想知道玩家在哪吐槽 Laplace 的人，以及每晚 20 点跑这件事的自动化任务。
> 账号：拉皇L（UID 3125055）　首页：https://space.bilibili.com/3125055

## 这套东西做什么

每天北京时间 09:00 自动做两件事：

1. **采集**（确定性脚本 `scripts/bilibili_feedback/collect.py`）
   拉取 Laplace 相关视频的**评论、楼中楼、弹幕**和动态下的**评论**，只留上次之后新增的条目。
2. **分类**（Cindy 定时任务里的 Agent）
   判断每条是否真的在讨论 Laplace，再整理成
   [1. 需求](#报告格式) / [2. bug](#报告格式) / [3. 其他反馈] 三段，写入
   `docs/feedback/bilibili/daily/YYYY-MM-DD.md`。

分两步是因为「算不算 Laplace 反馈」是语义判断（标题没写 Laplace 的视频里也可能在提意见），
而翻页、去重、风控重试是体力活，交给脚本比交给模型稳定且省 token。

## 手动跑

```bash
cd /Users/laplacetong/Laplace && source .venv/bin/activate

# 日常增量（只报新增）
python3 scripts/bilibili_feedback/collect.py --mode daily

# 动态流被风控时，用仓库里的种子清单补上 Laplace 时期的 12 条动态
python3 scripts/bilibili_feedback/collect.py --mode daily \
  --discovery docs/feedback/bilibili/seed-dynamics.json

# 全量回补历史（首次纳管窗口内的投稿 + 全部已知动态）
python3 scripts/bilibili_feedback/collect.py --mode backfill --discovery docs/feedback/bilibili/.state/discovery.json

# 只看某个视频
python3 scripts/bilibili_feedback/collect.py --mode backfill --bvid BV1k7RrBWEPv --no-http-discovery
```

无人值守时给 `--mode backfill` 加 `--backfill-days 220`（脚本默认值）：拉皇L 从 2026-05 才开始做 Laplace，
窗口再宽就会把 UP 主早年的抽卡视频也拖进来（一条视频 800+ 条评论，全是噪音）。

产物默认落在 `docs/feedback/bilibili/.state/`（已 gitignore）：

| 文件 | 内容 |
|:-----|:-----|
| `state.json` | 已知视频/动态、评论弹幕计数、已见条目 id —— 增量靠它，删掉等于重新全量 |
| `digest-<时间>.md` | 给 Agent 读的素材：按视频/动态分组的新增评论与弹幕 |
| `raw-<时间>.json` | 同一批数据的结构化版本，含作者、时间、赞数、楼中楼 |

`docs/feedback/bilibili/seed-dynamics.json`（进 Git）是手头上已知的 12 条 Laplace 时期动态清单，
动态流接口被风控时拿它当 `--discovery` 种子；新发现的动态靠接口或浏览器配方补。

常用参数：`--mid`（默认 3125055）、`--recheck-days`（30 天内的老内容仍会回看）、
`--backfill-days`（首次纳管只看最近 N 天的投稿，默认 220；**已纳管的老视频不会因此脱管**，
只要 B 站报的评论数 / 弹幕数变多就继续拉一轮）、`--discovery <file.json>`（外部投喂目标清单）、
`--no-http-discovery`。

### 定时任务

Cindy 自动化「B 站 Laplace 反馈日报」，cron `0 9 * * *`（Asia/Shanghai），本机执行，
静默运行（`silentWhenIdle`）：只有「采集整体失败」「浏览器需要登录验证」或「玩家反馈线上打不开 / 大面积答错」这类
严重 bug 才推送通知，其余只写文件。模型走订阅档，失败轮仍会通知。

项目待办由独立的推进任务消费日报，流程见 [反馈与交付闭环](../../sop/project-feedback-loop.md)。

## 数据通路（匿名接口为主，限流时已登录浏览器只读补查）

| 用途 | 接口 / 通路 |
|:-----|:-----|
| 投稿列表 | `GET /x/v2/medialist/resource/list?type=1&otype=2&biz_id=<mid>` |
| 视频元信息（aid / cid / 计数） | `GET /x/web-interface/view?bvid=` |
| 视频评论（主楼，全量翻页） | `GET /x/v2/reply/main?type=1&oid=<aid>&mode=3&next=<游标>` |
| 楼中楼 | `GET /x/v2/reply/reply?type=1&oid=<aid>&root=<rpid>` |
| 动态评论（按实际类型） | `GET /x/v2/reply/main?type=<comment_type>&oid=<comment_id_str>`（图文 `11`、专栏 `12`、视频动态 `1`、转发/纯文字 `17`；未知类型不猜，留待补查） |
| 弹幕 | `GET https://comment.bilibili.com/<cid>.xml` + `GET /x/v2/dm/web/seg.so?type=1&oid=<cid>` |
| 动态列表 | `GET /x/polymer/web-dynamic/v1/feed/space`（需 WBI 签名；风控时由已登录浏览器打开 `https://space.bilibili.com/3125055/dynamic` 补齐） |
| 限流/未知类型补查 | 复用本机已登录「拉皇L」的 `cindy_browser` 正常页面只读查看，整理成 JSON 经 `--ingest-browser <file.json>` 合并去重写入 `state.json` |

踩过的坑，改动前请先读：

- **旧接口 `/x/v2/reply` 现在只回 3 条**，不管 `ps` 传多大。全量翻页只能用 `reply/main` 的游标。
- **动态评论绝不能硬编码 `type=17&oid=dynamic_id`**（2026-12-01 修复）：B 站图文动态实际为 `comment_type=11`（`oid=rid`）、专栏为 `comment_type=12`（`oid=cvid`）、视频动态为 `comment_type=1`（`oid=aid`，与视频页共用评论区并统一按 `video:<rpid>` 去重）。若目标缺少合法 `comment_type` / `comment_id_str` 或为未知类型，脚本拒绝猜 `type=17`，保留在 `pending_targets` 交由浏览器补查。
- **请求评论时一个 cookie 都别发**。带上 buvid 指纹后 `reply/main` 会静默降级成 3 条热评，
  并且把 `cursor.is_end` 谎报成 `true`——不报错，只是 208 条评论变成 3 条。
  脚本里 `Client(anonymous=True)` 是默认值，只有动态流签名请求才走带 cookie 的通路。
- `spi` 接口返回的字段叫 `b_3` / `b_4`，**cookie 名必须是 `buvid3` / `buvid4`**，写错名字同样只降级不报错。
- `x/space/wbi/arc/search`（空间投稿接口）对本机 IP 长期返回 -412，已改用 medialist。
- **动态流与限流补查（浏览器只读兜底）**：
  - 接口触发 `-352 / 412 / 冷却` 或仍有待查目标（`--list-pending` 非空）时，**不再继续硬撞 HTTP 接口**，改为复用本机已登录「拉皇L」的 `cindy_browser` 打开正常网页（动态页 `https://space.bilibili.com/3125055/dynamic` 与各视频/动态详情页）只读读取评论与楼中楼。
  - 若浏览器未登录或需登录验证，先通知/交由 Laplace 完成登录，不绕过认证；若页面出现验证码或平台继续限流，立即停止该目标、记录 `status: "blocked"` 保留待查。
  - 浏览器读到的数据整理为 JSON 经 `--ingest-browser` 导入：仅 `ok` 与 `partial` 中**实际读到的评论**写入 `seen`；若页面统计数大于实际可见数（`partial`）或 `blocked`/`unknown`，保留 `fetch_failed=True` 与 `pending_reason`，防止静默漏掉。
- **被限流后不要硬撞**：`412 / 403 / 429` 或连续风控码会把本轮切入 4 分钟冷却，后续请求直接跳过。
  本轮没取到的目标在 `state.json` 里记 `fetch_failed`，经浏览器补查成功才清除；仍未成功则留到下一轮。

### 浏览器补查交接格式

09:00 日报只用本机 Cindy 专用 Chrome 补查。打开可能播放声音的页面前，从 `cindy_browser status` 核对 profile 为 Cindy、实际驱动为 browser runtime、未套用个人浏览器登录态。再只读检查该运行实例 `userDataDir/Default/Preferences` 中 `profile.content_settings.exceptions.sound`，确认 `https://[*.]bilibili.com,*` 与已见播放器内嵌来源 `https://s1.hdslb.com,*` 均为 `setting: 2`，目标与嵌入来源没有更具体的允许例外。站点规则由专用 Chrome 的「设置 → 声音」保存，验证须用新标签确认浏览器级静音，不能用标签临时静音替代。

确认不了静音时，跳过可能播放的页面，将对应目标及原因留待补查，照常执行接口采集与日报。短链、跳转和新增播放器来源须先通过不播放媒体的元数据核定并确认覆盖。除 B 站及已见嵌入来源以外保持原声音设置。

采集报告中的 `pending_targets` 和 `--list-pending` 提供目标。发现接口失败时，先在账号正常页面查找窗口内新增投稿与动态，并把实际核对过的新目标纳入本轮。视频动态与视频页共用评论，优先核对视频页。展开可见楼中楼，记录界面统计和实际可见数量。遇人机验证、继续限流或登录过期即停，保留原因。

导入 JSON 顶层使用 `targets` 数组，每项包含 `target`（`video` / `dynamic`）、`id`、`title`、`url`、`status`、`reason`、`reported_reply` 和 `threads`。主楼和楼中楼保留实际评论 ID、正文、时间和可见点赞，楼中楼放在主楼的 `replies`。视频记录可核实的 `reported_danmaku`，弹幕明细需有实际 ID、正文与 `video_offset`（秒）。动态记录实际 `comment_type`、`comment_id_str`。只有核实完整或页面确认空评论才标 `ok`。部分可见标 `partial`，无法访问标 `blocked` 或 `needs_login`，无法确定对象标 `unknown`。保存归档素材时合并本轮接口和浏览器文件，并保留当日已写入的条目。

## 已知边界（残余漏采边界）

- **平台折叠 / 审核不可见评论**：B 站统计数（如 10 条）可能包含被平台折叠、仅发布者可见或已删占位评论，页面可见条数（如 9 条）小于统计数时会被记为 `partial` 保留告警，无法强行读取平台隐藏条目。
- **弹幕拿不全**：统计数（如 62 条）含被折叠、屏蔽和历史池外的弹幕，脚本能拿到的是开放池（该视频 28 条）；纯浏览器补查场景默认核对评论与页面计数，不补抓已出池弹幕。
- **未知动态类型与未登录状态**：B 站新增非 `1/11/12/17` 评论类型的动态会被留待核查；若本机浏览器登录态失效或触发人机验证码，需 Laplace 介入验证后下轮补齐。
- **投稿列表只返回最近 50–100 条**：UP 主早年投稿看不到，但 Laplace 时期的投稿都在窗口内。
- **需要电脑开机且能访问 B 站**：定时任务跑在本机，不在服务器上。
- 报告与状态**不进 Git**（见 `.gitignore`），要长期存档到 GitHub 就把那两条忽略规则删掉。
  例外：`daily/2026-11-29-全量回补.md` 是首次全量盘点的基线，用 `git add -f` 单独存档。

## 报告格式

`docs/feedback/bilibili/daily/YYYY-MM-DD.md`：

```markdown
# B 站反馈日报 2026-11-30

## 1. 需求
- **按 box 智能配队** — 野比大丑（赞 56）· [demo 演示视频](https://www.bilibili.com/video/BV1k7RrBWEPv) · 2026-05-05
  希望能读玩家的从者仓库，直接生成可用队伍。同诉求另有 2 人。

## 2. bug
- **千利休 30 单充被识别为无自充** — 拉皇L 已在评论回复修复 · 同上视频 · 2026-05-05

## 3. 其他反馈
- 夸夸、玩梗、追问更新时间等，无行动项。

## 本轮采集概况
- 新增评论 X 条 / 弹幕 Y 条，来源：3 个视频、1 条动态
- 采集告警：无
```

判定口径：**bug** = 说错了什么、算错了什么、打不开、答非所问；**需求** = 希望加什么、改什么；
其余进**其他反馈**。玩家之间互聊 FGO 剧情、与 Laplace 无关的，直接丢弃。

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

Cindy 自动化「B 站 Laplace 反馈日报」，cron `0 20 * * *`（Asia/Shanghai），本机执行，
静默运行（`silentWhenIdle`）：只有「采集整体失败」或「玩家反馈线上打不开 / 大面积答错」这类
严重 bug 才推送通知，其余只写文件。模型走订阅档，失败轮仍会通知。

项目待办由独立的推进任务消费日报，流程见 [反馈与交付闭环](../../sop/project-feedback-loop.md)。

## 数据通路（全部匿名只读）

| 用途 | 接口 |
|:-----|:-----|
| 投稿列表 | `GET /x/v2/medialist/resource/list?type=1&otype=2&biz_id=<mid>` |
| 视频元信息（aid / cid / 计数） | `GET /x/web-interface/view?bvid=` |
| 视频评论（主楼，全量翻页） | `GET /x/v2/reply/main?type=1&oid=<aid>&mode=3&next=<游标>` |
| 楼中楼 | `GET /x/v2/reply/reply?type=1&oid=<aid>&root=<rpid>` |
| 动态评论 | `GET /x/v2/reply/main?type=17&oid=<动态 id>` |
| 弹幕 | `GET https://comment.bilibili.com/<cid>.xml` + `GET /x/v2/dm/web/seg.so?type=1&oid=<cid>` |
| 动态列表 | `GET /x/polymer/web-dynamic/v1/feed/space`（需 WBI 签名） |

踩过的坑，改动前请先读：

- **旧接口 `/x/v2/reply` 现在只回 3 条**，不管 `ps` 传多大。全量翻页只能用 `reply/main` 的游标。
- **请求评论时一个 cookie 都别发**。带上 buvid 指纹后 `reply/main` 会静默降级成 3 条热评，
  并且把 `cursor.is_end` 谎报成 `true`——不报错，只是 208 条评论变成 3 条。
  脚本里 `Client(anonymous=True)` 是默认值，只有动态流签名请求才走带 cookie 的通路。
- `spi` 接口返回的字段叫 `b_3` / `b_4`，**cookie 名必须是 `buvid3` / `buvid4`**，写错名字同样只降级不报错。
- `x/space/wbi/arc/search`（空间投稿接口）对本机 IP 长期返回 -412，已改用 medialist。
- **动态流与动态详情极易风控**（`code=-352`）。动态列表失败时用浏览器登录态兜底：
  `cindy_browser` 的 `action:"recipe"`，`site: "space.bilibili.com"`、`recipeId: "user-dynamics"`、
  `inputs: {uid:"3125055", limit:"30"}`；步骤是先 `navigate` 到 `https://space.bilibili.com/{{uid}}/dynamic`，
  再 `evaluate` 里 `fetch('https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/space?host_mid={{uid|js}}&timezone_offset=-480', {credentials:'include'})`，
  输出 `[{url:"https://t.bilibili.com/<id>", title, desc, pub_ts}]`，写成 `discovery.json` 后带 `--discovery` 重跑。
  配方在本机浏览器层里，换机器要重新存一次；`fn` 里的变量必须加 `|js`，`evaluate` 步必须带 `guard.url`。
- **被限流后不要硬撞**：`412 / 403 / 429` 或连续风控码会把本轮切入 4 分钟冷却，后续请求直接跳过。
  本轮没取到的目标在 `state.json` 里记 `fetch_failed`，**下一轮无条件重试**，不会当成「已核对」漏掉。
  手动连着跑两三轮全量最容易触发限流，间隔十几分钟再跑。

## 已知边界

- **弹幕拿不全**：统计数（如 62 条）含被折叠、屏蔽和历史池外的弹幕，脚本能拿到的是开放池（该视频 28 条）。
- **专栏评论未采集**：图文动态（opus / read）正文下的评论暂未接入，只收动态流里 `type=17` 的评论。
- **投稿列表只返回最近 50 条**：UP 主早年投稿看不到，但 Laplace 时期的投稿都在窗口内。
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

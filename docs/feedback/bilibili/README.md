# B 站反馈采集与日报

> 面向：想知道玩家在哪吐槽 Laplace 的人，以及每晚 20 点跑这件事的自动化任务。
> 账号：拉皇L（UID 3125055）　首页：https://space.bilibili.com/3125055

## 这套东西做什么

每晚 20:00 自动做两件事：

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

# 全量回补历史（默认只收 400 天内发布的投稿）
python3 scripts/bilibili_feedback/collect.py --mode backfill

# 只看某个视频
python3 scripts/bilibili_feedback/collect.py --mode backfill --bvid BV1k7RrBWEPv --no-http-discovery
```

产物默认落在 `docs/feedback/bilibili/.state/`（已 gitignore）：

| 文件 | 内容 |
|:-----|:-----|
| `state.json` | 已知视频/动态、评论弹幕计数、已见条目 id —— 增量靠它，删掉等于重新全量 |
| `digest-<时间>.md` | 给 Agent 读的素材：按视频/动态分组的新增评论与弹幕 |
| `raw-<时间>.json` | 同一批数据的结构化版本，含作者、时间、赞数、楼中楼 |

常用参数：`--mid`（默认 3125055）、`--recheck-days`（30 天内的老内容仍会回看）、
`--backfill-days`、`--discovery <file.json>`（外部投喂目标清单）、`--no-http-discovery`。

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

## 已知边界

- **弹幕拿不全**：统计数（如 62 条）含被折叠、屏蔽和历史池外的弹幕，脚本能拿到的是开放池（该视频 28 条）。
- **专栏评论未采集**：图文动态（opus / read）正文下的评论暂未接入，只收动态流里 `type=17` 的评论。
- **需要电脑开机且能访问 B 站**：定时任务跑在本机，不在服务器上。
- 报告与状态**不进 Git**（见 `.gitignore`），要长期存档到 GitHub 就把那两条忽略规则删掉。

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

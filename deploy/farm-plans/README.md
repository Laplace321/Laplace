# 配队预算：本机计算 → 发布到服务器（ADR-040）

服务器只读检索结果包，不参与计算。白名单在 `server/config/farm_whitelist.json`（Laplace 维护），排序与辅助模板在 `server/config/farm_supports.json`。

## 1. 保证本机数据与服务器一致

结果包记录「事实库快照指纹 + 解析器版本 + 规则指纹」。先让本机事实库与服务器同版本：

```bash
source .venv/bin/activate
git checkout develop && git pull
python -m server.gamedata build --region CN --fetch
python -m server.gamedata build --region JP --fetch
```

服务器同步为每 6 小时一次（`deploy/gamedata-sync`）；两边从同一 Atlas 快照构建时指纹相同。之后服务器数据若更新，在线结果仍可用，但会标注「游戏数据或推荐规则在计算之后有更新，结果待重算」。

## 2. 计算

```bash
python -m server.calc.farm_plans build --region CN     # 增量：指纹未变的关卡跳过
python -m server.calc.farm_plans build --region JP
python -m server.calc.farm_plans status --region CN    # 查看结果包
```

`--force` 忽略指纹全部重算；`--limit N` 只算前 N 个关卡（试跑）。每个关卡约 10 秒。

## 3. 发布

```bash
python -m server.calc.farm_plans publish --region CN --host <ssh 主机别名>
python -m server.calc.farm_plans publish --region JP --host <ssh 主机别名>
```

先上传为临时文件，再在服务器上原子改名为 `/opt/laplace/server/data/farm_plans_{区服}.sqlite`；服务进程检测到文件更新后自动重新打开，无需重启。结果包不进 Git。

## 在线行为

| 关卡 | 行为 |
|---|---|
| 在结果包中 | 直接返回已算的编队（「指定打手 / 辅助」= 过滤），毫秒级 |
| 不在结果包、属于难关（90++ / 高难 / 冠位戴冠战） | 不做现场计算，说明尚未预算并引导玩家给出编队验证 |
| 不在结果包、普通关卡 | 限时现场计算（约 20 秒） |

冠位戴冠战规则当前暂停：编队限制与冠位强化加成尚未模拟（R6.8 补齐后启用）。

# 游戏数据定时同步（v0.6 重构 R4）

在服务器上每 6 小时运行一次 `python -m server.gamedata sync`：检测 Atlas（JP / CN）与 Mooncell 数据变化，有变化才下载与重建事实库，异常通过 `.env` 中已配置的 Bark / Telegram 告警。

> ⚠️ 安装、更新本同步任务属于线上服务器变更，必须先得到 Laplace 明确授权（AGENTS.md 禁止事项）。
>
> 状态：2026-11-28 已在线上服务器安装运行；同日先后更新至 develop@0e1a4ec（内容域）、1021a10（R5.2）、e1e5ce5（R5.3）、322f25c（R5.5，解析器 r5f：保留负向特性）、0fa5e8e（R5.7，解析器 r5g：魔术礼装）、8966e21（R6.1，解析器 r6b：计算常量、关卡羁绊、助战数值）。更新同步代码时按下方「更新代码」执行，同样需要授权。

## 运行方式

- **独立容器**：`run.sh` 用 `laplace-gamedata-sync` 镜像启动一次性容器（`--rm`、内存上限 1600 MB、1 CPU），只挂载数据目录。线上 `laplace` 容器不受影响。
- **R5.7 起**：同步会额外下载 `nice_mystic_code.json`（魔术礼装，约 200 KB）。
- **写入范围**：仅写入 `server/data/raw/`、`server/data/gamedata_{JP,CN}.sqlite`、`server/data/gamedata_sync_status.json`；不修改旧版 `servants_db.json` 等文件。
- **重叠保护**：宿主机 `flock` 与程序内文件锁双重保护。
- **失败回退**：构建失败时上一版事实库保持不变（原子替换），并发送 CRITICAL 告警；恢复时发送 RECOVERY。
- **代码与数据一致**：解析器版本变化时即使上游数据未变也会重建。

R8 切换上线后，主镜像已包含新数据层，可将 `IMAGE` 改为 `laplace:latest` 并删除独立的同步镜像。

## 安装步骤（需授权后执行）

```bash
# 1. 独立检出 develop（不影响 /opt/laplace 的线上 main 检出）
git clone -b develop https://github.com/Laplace321/Laplace.git /opt/laplace-sync
cd /opt/laplace-sync

# 2. 构建同步镜像
docker build --build-arg BUILD_VERSION=$(git rev-parse --short HEAD) -t laplace-gamedata-sync:latest .

# 3. 首次手动运行（首次需下载约 300 MB 快照与关卡明细，约 10 分钟）
./deploy/gamedata-sync/run.sh; tail -50 /opt/laplace/server/logs/gamedata_sync.log
cat /opt/laplace/server/data/gamedata_sync_status.json

# 4. 安装定时任务与日志轮转
cp deploy/gamedata-sync/laplace-gamedata-sync.cron /etc/cron.d/laplace-gamedata-sync
cp deploy/gamedata-sync/logrotate.conf /etc/logrotate.d/laplace-gamedata-sync
```

## 更新代码

```bash
cd /opt/laplace-sync && git pull
docker build --build-arg BUILD_VERSION=$(git rev-parse --short HEAD) -t laplace-gamedata-sync:latest .
```

## 卸载

```bash
rm -f /etc/cron.d/laplace-gamedata-sync /etc/logrotate.d/laplace-gamedata-sync
docker rmi laplace-gamedata-sync:latest
# 数据文件按需保留：/opt/laplace/server/data/raw、gamedata_*.sqlite、gamedata_sync_status.json
```

## 资源评估（2026-11-28）

- 单区服构建峰值内存约 1.1 GB（本地实测）；服务器总内存 3.5 GB、可用约 1.8 GB，区服按顺序构建。
- 磁盘：原始快照 + 关卡明细缓存 + 两个事实库约 500 MB（服务器剩余 43 GB）。
- 网络：无变化时每次只请求 Atlas `info.json` 与 Mooncell 修订号；有变化时下载完整导出。

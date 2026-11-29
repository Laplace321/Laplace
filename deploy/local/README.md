# 本地「类线上」环境

与线上同一套部署结构，用于重构完成后的整体验证：

| | 线上 | 本地 |
|---|---|---|
| 应用镜像 | `Dockerfile`，`BUILD_VERSION=$(git rev-parse --short HEAD)` | 同一 `Dockerfile`、同样的版本戳规则（`laplace:local`） |
| 反代 | nginx：`demo/` 静态页、`/api` `/admin` 反代、`/faces` 本地缓存 + Atlas 回源 | 同样的路由（`deploy/local/nginx.conf`，去掉 HTTPS） |
| 数据 / 日志 | 挂载 `/opt/laplace/server/{data,logs}` | 挂载 `~/LaplaceLocal/{data,logs}`（与开发目录隔离，容器启动时的数据重建不会改动仓库） |
| 配置 | `/opt/laplace/.env` | 仓库根目录 `.env` |
| 查询链路 | 旧链路（`LAPLACE_QUERY_PATH` 未设置） | 默认新链路 `ir`，可 `LAPLACE_QUERY_PATH=legacy deploy/local/up.sh` 切回 |

## 使用

```bash
deploy/local/up.sh                 # 同步数据 → 构建 → 启动 → 健康检查
open http://127.0.0.1:8088/        # 页面（与线上相同的前端）
curl http://127.0.0.1:8088/api/health
docker logs -f laplace-local       # 应用日志；追踪日志在 ~/LaplaceLocal/logs
docker compose -f deploy/local/docker-compose.yml down   # 停止
```

- 端口：页面 / 接口 8088（经 nginx），后端直连 127.0.0.1:8001；本机 8000 留给开发服务。
- 数据：`up.sh` 每次把开发目录的运行时数据（事实库、配队预算、共享队伍、`raw/` 规则表等）同步到 `~/LaplaceLocal/data`，不含体积大的关卡明细缓存与会话检查点。
- 首次启动容器会按版本号重建旧版数据（约 4 分钟，与线上一致）；之后同版本不再重建。
- 会话检查点（多轮追问的上一轮）存放在 Docker 卷 `laplace-local-state`：macOS 目录挂载不支持 SQLite WAL 模式。
- 前端需通过流式接口 `/api/chat/stream` 测试（新查询链路接在流式链路上）。

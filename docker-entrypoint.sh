#!/bin/sh
set -e

echo "=== Laplace Container Starting ==="

# ── 从挂载的 .env 文件加载环境变量（volume 挂载模式） ──
if [ -f "/app/.env" ]; then
    echo "[init] Loading .env from mounted volume..."
    set -a
    . /app/.env
    set +a
fi

# ── 数据检查（v1.0：事实库由同步服务 `python -m server.gamedata sync` 构建并原子替换，容器启动不再构建数据） ──
BUILD_VER=$(cat /app/.build_version 2>/dev/null || echo "unknown")
echo "[init] Build version: ${BUILD_VER}"
for f in server/data/gamedata_CN.sqlite server/data/gamedata_JP.sqlite; do
    if [ ! -f "$f" ]; then
        echo "[init] WARNING: $f not found — data questions will reply '暂不可用' until the gamedata sync has run"
    fi
done
if [ ! -f "server/data/shared_teams.sqlite" ]; then
    echo "[init] WARNING: server/data/shared_teams.sqlite not found — team recommendations will report no shared teams"
fi

# ── 持久化应用日志（防止 docker rm 后丢失） ──
APP_LOG_DIR="server/logs"
APP_LOG_FILE="${APP_LOG_DIR}/app.log"
mkdir -p "${APP_LOG_DIR}"

{
    echo ""
    echo "======== Container Start: $(date '+%Y-%m-%d %H:%M:%S %Z') ========"
} >> "${APP_LOG_FILE}"

echo "[start] Launching uvicorn on 0.0.0.0:8000 ..."
echo "[start] App log persisted to: ${APP_LOG_FILE}"

exec python3 -m uvicorn server.main:app \
    --host 0.0.0.0 \
    --port 8000 \
    --workers "${UVICORN_WORKERS:-1}" \
    --timeout-keep-alive 75 \
    --log-config server/config/uvicorn_log_config.json

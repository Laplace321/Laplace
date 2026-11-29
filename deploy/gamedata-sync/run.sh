#!/usr/bin/env bash
# Laplace 游戏数据定时同步（宿主机 cron 调用）。
# 在独立容器中运行 `python -m server.gamedata sync`，只写入数据目录下的 raw/ 与 gamedata_* 文件，
# 不触碰线上服务正在使用的旧数据文件。容器有内存上限，同一时刻只运行一个实例。
set -euo pipefail

DATA_DIR="${DATA_DIR:-/opt/laplace/server/data}"
LOG_DIR="${LOG_DIR:-/opt/laplace/server/logs}"
ENV_FILE="${ENV_FILE:-/opt/laplace/.env}"
IMAGE="${IMAGE:-laplace-gamedata-sync:latest}"
MEMORY_LIMIT="${MEMORY_LIMIT:-1600m}"
REGIONS="${REGIONS:-CN JP}"  # 先国服：日服库按 ID 关联国服中文名
LOCK_FILE="${LOCK_FILE:-/var/lock/laplace-gamedata-sync.lock}"

mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/gamedata_sync.log"

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "$(date -Is) skip: another sync is running" >> "$LOG_FILE"
    exit 0
fi

region_args=()
for region in $REGIONS; do
    region_args+=(--region "$region")
done

echo "$(date -Is) start: image=$IMAGE regions=$REGIONS" >> "$LOG_FILE"
set +e
docker run --rm \
    --name laplace-gamedata-sync \
    --memory "$MEMORY_LIMIT" \
    --cpus 1 \
    --env-file "$ENV_FILE" \
    -v "$DATA_DIR":/app/server/data \
    --entrypoint python \
    "$IMAGE" -m server.gamedata sync "${region_args[@]}" >> "$LOG_FILE" 2>&1
code=$?
set -e
echo "$(date -Is) end: exit=$code" >> "$LOG_FILE"
exit "$code"

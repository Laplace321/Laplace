#!/usr/bin/env bash
# 本地「类线上」环境：同步数据 → 按当前提交构建镜像 → 启动 → 健康检查（与线上部署流程一致）
set -euo pipefail
cd "$(dirname "$0")/../.."
LOCAL_HOME="${LAPLACE_LOCAL_HOME:-$HOME/LaplaceLocal}"
PORT="${LAPLACE_LOCAL_PORT:-8088}"
export LAPLACE_LOCAL_HOME="$LOCAL_HOME" BUILD_VERSION="$(git rev-parse --short HEAD)"
mkdir -p "$LOCAL_HOME/data" "$LOCAL_HOME/logs"

# 1. 数据：复制开发目录的运行时数据（含运行时读取的 raw/ 规则表；不含体积大的关卡明细缓存与会话检查点），开发数据不被容器改动
rsync -a --delete \
  --exclude 'raw/*_quests/' --exclude 'checkpoints.db*' --exclude '.data_build_version' --exclude '*.building.sqlite*' --exclude '*-journal' \
  server/data/ "$LOCAL_HOME/data/"

# 2. 构建并启动（镜像版本戳 = 当前提交，与线上 BUILD_VERSION 规则一致）
docker compose -f deploy/local/docker-compose.yml up -d --build

# 3. 健康检查（线上为最多 12 次 × 5 秒）
for i in $(seq 1 "${HEALTH_RETRIES:-48}"); do  # 线上为 12 次；本地首次启动会按版本重建旧版数据（约 4 分钟）
  STATUS=$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:${PORT}/api/health" || true)
  if [ "$STATUS" = "200" ]; then
    echo "✅ 本地类线上环境已就绪：http://127.0.0.1:${PORT}/（版本 ${BUILD_VERSION}）"
    exit 0
  fi
  echo "⏳ 第 $i 次：status=$STATUS，5 秒后重试..."
  sleep 5
done
echo "❌ 未就绪，查看日志：docker logs laplace-local" >&2
exit 1

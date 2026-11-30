#!/usr/bin/env bash
# mail-mcp 一键部署（在飞牛 NAS 的项目根目录执行：sudo bash install.sh）
set -euo pipefail
cd "$(dirname "$0")"

echo "== mail-mcp 部署 =="

command -v docker >/dev/null 2>&1 || { echo "未找到 docker，请先在飞牛应用中心安装 Docker"; exit 1; }
if docker compose version >/dev/null 2>&1; then
  COMPOSE=(docker compose)
elif command -v docker-compose >/dev/null 2>&1; then
  COMPOSE=(docker-compose)
else
  echo "未找到 docker compose 插件"; exit 1
fi
echo "使用：${COMPOSE[*]}"

if [ ! -f .env ]; then
  cp .env.example .env
  echo "已从 .env.example 生成 .env"
fi

if grep -q '^ACCESS_TOKEN=change-me-to-a-long-random-string' .env; then
  TOKEN="$(openssl rand -hex 32 2>/dev/null || head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  sed -i "s|^ACCESS_TOKEN=.*|ACCESS_TOKEN=${TOKEN}|" .env
  echo "已自动生成 ACCESS_TOKEN 并写入 .env"
fi

if grep -Eq 'yourname@|abcdefghijklmnop|00000000-0000-0000' .env; then
  echo
  echo "⚠️  .env 里还是示例凭据，服务能起来但邮箱连不上。"
  echo "    现在按 CTRL+C 中止、vi .env 填好再跑；或直接继续先构建，稍后改完执行："
  echo "    ${COMPOSE[*]} up -d --force-recreate"
  echo
fi

COMPOSE_FILE="docker-compose.yml"
if [ -d wheels ] && [ -n "$(ls -A wheels/*.whl wheels/*.tar.gz 2>/dev/null || true)" ]; then
  COMPOSE_FILE="docker-compose.offline.yml"
  echo "检测到离线 wheels，使用 Dockerfile.offline 构建（不需要连 PyPI）"
fi
export COMPOSE_FILE
"${COMPOSE[@]}" -f "$COMPOSE_FILE" up -d --build

echo "等待服务就绪 ..."
READY=0
for _ in $(seq 1 30); do
  if command -v curl >/dev/null 2>&1 && curl -fsS http://127.0.0.1:8788/health >/dev/null 2>&1; then
    READY=1; break
  fi
  sleep 2
done
if [ "$READY" -eq 1 ]; then
  echo "健康检测通过"
else
  echo "健康检测超时，看日志：${COMPOSE[*]} -f $COMPOSE_FILE logs --tail=50"
  exit 1
fi

"${COMPOSE[@]}" -f "$COMPOSE_FILE" ps
NAS_IP="$(hostname -I 2>/dev/null | awk '{print $1}' || echo '<NAS内网IP>')"
TOKEN="$(grep '^ACCESS_TOKEN=' .env | cut -d= -f2-)"
echo
echo "== 接下来三步 =="
echo "1) Outlook 授权： ${COMPOSE[*]} -f $COMPOSE_FILE exec mail-mcp python -m app.cli auth-outlook"
echo "2) 首次同步：     ${COMPOSE[*]} -f $COMPOSE_FILE exec mail-mcp python -m app.cli sync"
echo "3) Web 工作台：   http://${NAS_IP}:8788   （右上角访问令牌：${TOKEN}）"
echo "   MCP 端点：     http://${NAS_IP}:8787/mcp"
echo "   OpenClaw 配置见 openclaw.example.json / INSTALL.md 第 5 节"
echo
echo "⚠️ 只留局域网访问，不要把 8787/8788 映射到公网或 Cloudflare Tunnel。"

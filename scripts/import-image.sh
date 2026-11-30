#!/usr/bin/env bash
# 在飞牛 NAS 上导入镜像并启动（不需要 Python、pip 或联网构建）
set -euo pipefail
cd "$(dirname "$0")/.."
[ -f mail-mcp-image.tar.gz ] || { echo "缺少 mail-mcp-image.tar.gz"; exit 1; }
if [ ! -f .env ]; then
  cp .env.example .env
  echo "已生成 .env，请先填好凭据再编辑：vi .env"
fi
if grep -q '^ACCESS_TOKEN=change-me-to-a-long-random-string' .env; then
  TOKEN="$(openssl rand -hex 32 2>/dev/null || head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  sed -i "s|^ACCESS_TOKEN=.*|ACCESS_TOKEN=${TOKEN}|" .env
  echo "已自动生成 ACCESS_TOKEN"
fi
gunzip -c mail-mcp-image.tar.gz | docker load
docker compose -f docker-compose.image.yml up -d
sleep 3
curl -fsS http://127.0.0.1:8788/health || { echo "健康检查失败，看日志：docker compose -f docker-compose.image.yml logs --tail=50"; exit 1; }
echo "启动完成。Web: http://<NAS_IP>:8788   MCP: http://<NAS_IP>:8787/mcp"
echo "别忘了：docker compose -f docker-compose.image.yml exec mail-mcp python -m app.cli auth-outlook"

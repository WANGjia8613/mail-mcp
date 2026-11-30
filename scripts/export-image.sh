#!/usr/bin/env bash
# 在能联网的 Docker 主机上把整个应用打成镜像 tar.gz（供完全离线的 NAS 导入）
set -euo pipefail
cd "$(dirname "$0")/.."
if [ ! -d wheels ] || [ -z "$(find wheels -maxdepth 1 -type f -print -quit)" ]; then
  echo "缺少 wheels/，请先执行：bash scripts/fetch-wheels.sh"; exit 1
fi
docker build -f Dockerfile.offline -t mail-mcp:offline .
docker save mail-mcp:offline | gzip -c > mail-mcp-image.tar.gz
echo "已生成 mail-mcp-image.tar.gz（$(du -h mail-mcp-image.tar.gz | cut -f1)）"
echo "把这个文件连同 docker-compose.image.yml、.env、openclaw.example.json 拷到 NAS，"
echo "然后执行：bash scripts/import-image.sh"

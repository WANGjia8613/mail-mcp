#!/usr/bin/env bash
# 在「能联网且装了 Docker」的机器上执行一次，重新生成 wheels/ 目录。
# 用 python:3.12-slim 容器下载，保证 wheel 与目标镜像完全相同（Linux / CPython 3.12）。
# 会先清空 wheels/，再按 constraints.txt 的精确版本下载，保证与在线构建一致。
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p wheels
find wheels -maxdepth 1 -type f ! -name README.md -delete
INDEX="${PIP_INDEX_URL:-https://pypi.org/simple}"
echo "使用索引：${INDEX}"
docker run --rm \
  -e "PIP_INDEX_URL=${INDEX}" \
  -v "$PWD/requirements.txt:/requirements.txt:ro" \
  -v "$PWD/constraints.txt:/constraints.txt:ro" \
  -v "$PWD/wheels:/wheels" \
  python:3.12-slim \
  sh -c 'pip download --dest /wheels -c /constraints.txt -r /requirements.txt'
COUNT="$(find wheels -maxdepth 1 -type f -name '*.whl' | wc -l)"
echo "完成：wheels/ 共 ${COUNT} 个安装包（约 $(du -sh wheels | cut -f1)）"
echo "接下来务必跑一遍 scripts/verify-offline-wheels.sh 再打包。"

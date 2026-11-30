#!/bin/bash
# 离线依赖自检：不联网、只用 wheels/ 目录解析 requirements.txt。
# 用途：改 requirements.txt 或换 wheels 后先跑一遍，避免「拿到 NAS 上构建才炸」。
# 用法：bash scripts/verify-offline-wheels.sh
set -eu
cd "$(dirname "$0")/.."

BASE_IMAGE="${BASE_IMAGE:-python:3.12-slim}"
if ! docker image inspect "$BASE_IMAGE" >/dev/null 2>&1; then
  echo "!! 本地没有 $BASE_IMAGE，需要先联网拉一次（这是离线构建唯一的联网点）" >&2
fi

echo "== 检查 wheels/ 里每个文件是否都留在 requirements 的依赖树内 =="
docker run --rm -v "$PWD":/w -w /w "$BASE_IMAGE" \
  sh -c 'pip install --no-index --disable-pip-version-check --dry-run \
           --find-links=/w/wheels -c /w/constraints.txt -r /w/requirements.txt'

echo "== OK：wheels/ 可完全离线满足 requirements.txt =="

#!/bin/sh
# 以 root 启动只为把数据卷属主改成运行用户，随后立刻降权执行主进程。
set -e

if [ "$(id -u)" = "0" ]; then
  DATA_DIR="${DATA_DIR:-/data}"
  mkdir -p "$DATA_DIR" 2>/dev/null || true
  # 老部署的数据目录属于 root，这里顺手改属主（失败也不阻塞启动，后面写入会报错）
  chown -R app:app "$DATA_DIR" 2>/dev/null || true
  if command -v setpriv >/dev/null 2>&1; then
    exec setpriv --reuid=app --regid=app --init-groups "$@"
  fi
  echo "warn: setpriv 不存在，退回 root 运行" >&2
fi

exec "$@"

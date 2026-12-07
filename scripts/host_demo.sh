#!/usr/bin/env bash
# 在**裸机 Linux + root + cgroup v2** 上运行两个样例演示（不依赖 Docker）。
# 会在 /sys/fs/cgroup 下创建 cgdoctor-demo-* 组并在结束时清理。
# 用法: sudo bash scripts/host_demo.sh [API_PORT]
set -euo pipefail

PORT="${1:-8000}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "请以 root 运行（需要在 /sys/fs/cgroup 下创建演示 cgroup）：sudo bash $0" >&2
  exit 1
fi

if [[ "$(stat -fc %T /sys/fs/cgroup 2>/dev/null || true)" != "cgroup2fs" ]]; then
  echo "/sys/fs/cgroup 不是 cgroup v2（stat -fc %T 应为 cgroup2fs）" >&2
  exit 1
fi

PYTHON="${PYTHON:-python3}"
if ! "$PYTHON" -c "import fastapi, uvicorn" 2>/dev/null; then
  echo "缺少运行依赖，先安装：$PYTHON -m pip install -r $ROOT/requirements.txt" >&2
  exit 1
fi

cd "$ROOT"
echo "[host-demo] 启动 cgroup-doctor 于 127.0.0.1:${PORT} ..."
CGROUP_ROOT=/sys/fs/cgroup PROC_ROOT=/proc \
  "$PYTHON" -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" \
  >"/tmp/cgdoctor-host-api-${PORT}.log" 2>&1 &
API_PID=$!
trap 'kill "$API_PID" 2>/dev/null || true' EXIT

for _ in $(seq 1 50); do
  if curl -fsS "http://127.0.0.1:${PORT}/healthz" >/dev/null 2>&1; then break; fi
  sleep 0.3
done

echo "[host-demo] 运行样例场景 ..."
CGROUP_ROOT=/sys/fs/cgroup PROC_ROOT=/proc \
  "$PYTHON" demo/lab_scenario.py --base-url "http://127.0.0.1:${PORT}" --root /sys/fs/cgroup

echo "[host-demo] 演示完成；API 日志: /tmp/cgdoctor-host-api-${PORT}.log"

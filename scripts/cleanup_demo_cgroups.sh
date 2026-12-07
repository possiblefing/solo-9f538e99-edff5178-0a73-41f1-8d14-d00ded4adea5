#!/usr/bin/env bash
# 清理 cgroup-doctor 演示遗留的 cgdoctor-demo-* cgroup（需 root + cgroup v2）。
# 会先杀掉这些组 cgroup.procs 中的进程，再按深度优先删除目录。
set -euo pipefail

CG_ROOT="${CGROUP_ROOT:-/sys/fs/cgroup}"
PREFIX="${DEMO_PREFIX:-cgdoctor-demo}"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "请以 root 运行：sudo bash $0" >&2
  exit 1
fi

mapfile -t DIRS < <(find "$CG_ROOT" -maxdepth 3 -type d -name "${PREFIX}*" 2>/dev/null | sort -r)

if [[ ${#DIRS[@]} -eq 0 ]]; then
  echo "没有发现 ${PREFIX}* 演示 cgroup。"
  exit 0
fi

for d in "${DIRS[@]}"; do
  echo "== $d"
  if [[ -f "$d/cgroup.procs" ]]; then
    while read -r pid; do
      [[ -n "$pid" ]] && kill -9 "$pid" 2>/dev/null || true
    done < "$d/cgroup.procs"
  fi
done

sleep 1

for d in "${DIRS[@]}"; do
  # 深度优先：先删子目录
  find "$d" -depth -type d -print 2>/dev/null | while read -r sub; do
    rmdir "$sub" 2>/dev/null && echo "rmdir $sub" || echo "跳过(非空?): $sub"
  done
done
echo "清理完成。"

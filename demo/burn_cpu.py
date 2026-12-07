#!/usr/bin/env python3
"""样例负载：多进程 CPU 忙等，用于真实制造 cgroup v2 CPU 限流。

仅使用 Python 标准库。典型用法：

    python3 demo/burn_cpu.py --workers 4 --duration 30 \\
        --cgroup /sys/fs/cgroup/cgdoctor-demo-ancestor/worker

若指定 ``--cgroup``，进程会在 fork worker **之前**把自身 PID 写入
``<cgroup>/cgroup.procs``，使随后 fork 的 worker 继承该 cgroup 归属。
不指定时则运行在当前进程所在 cgroup（本地自测时即本环境根组）。
"""

from __future__ import annotations

import argparse
import multiprocessing as mp
import os
import signal
import sys
import time


def _spin(stop_at: float) -> int:
    x = 0
    while time.monotonic() < stop_at:
        # 纯整数忙等，避免调用 sleep/IO，稳定吃满分配到的 CPU。
        for _ in range(2_000_000):
            x = (x * 1103515245 + 12345) & 0x7FFFFFFF
    return x


def _worker(duration: float) -> None:
    try:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
    except (ValueError, OSError):
        pass
    _spin(time.monotonic() + duration)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="cgroup-doctor 样例 CPU 施压负载")
    parser.add_argument("--workers", type=int, default=4, help="忙等 worker 进程数")
    parser.add_argument("--duration", type=float, default=20.0, help="持续秒数")
    parser.add_argument(
        "--cgroup",
        default=None,
        help="可选：目标 cgroup v2 目录绝对路径；启动时把自身移入该组",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if args.cgroup:
        procs_file = os.path.join(args.cgroup, "cgroup.procs")
        with open(procs_file, "w", encoding="utf-8") as handle:
            handle.write(str(os.getpid()))
        print(f"[burn_cpu] parent pid={os.getpid()} moved into {args.cgroup}", flush=True)

    ctx = mp.get_context("fork")
    workers = [ctx.Process(target=_worker, args=(args.duration,)) for _ in range(args.workers)]
    for proc in workers:
        proc.start()
    print(
        f"[burn_cpu] parent={os.getpid()} workers={args.workers} "
        f"duration={args.duration:g}s worker_pids={[p.pid for p in workers]}",
        flush=True,
    )

    def _terminate_all(*_signals: object) -> None:
        for proc in workers:
            if proc.is_alive():
                proc.terminate()

    signal.signal(signal.SIGTERM, _terminate_all)
    signal.signal(signal.SIGINT, _terminate_all)

    deadline = time.monotonic() + args.duration
    try:
        while time.monotonic() < deadline:
            time.sleep(0.2)
            if not any(proc.is_alive() for proc in workers):
                break
    finally:
        for proc in workers:
            proc.join(timeout=2)
            if proc.is_alive():
                proc.kill()
                proc.join(timeout=1)
    print("[burn_cpu] finished", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

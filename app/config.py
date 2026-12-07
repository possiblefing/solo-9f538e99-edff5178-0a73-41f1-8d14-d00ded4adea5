"""运行配置。

所有路径与采样边界均可通过环境变量覆盖：

* ``CGROUP_ROOT``：cgroup v2 根目录，默认 ``/sys/fs/cgroup``。
  Docker Compose 中把宿主 cgroup v2 只读挂载到 ``/host/sys/fs/cgroup``。
* ``PROC_ROOT``：proc 根目录，默认 ``/proc``。
  Compose 中把宿主 ``/proc`` 只读挂载到 ``/host/proc``，从而可以按
  **宿主 PID** 查询进程。
"""

from __future__ import annotations

import os
from dataclasses import dataclass


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _root_env(name: str, default: str) -> str:
    raw = os.environ.get(name, default)
    if raw is None:
        return default
    return raw.rstrip("/") or "/"


@dataclass(frozen=True)
class Settings:
    cgroup_root: str = "/sys/fs/cgroup"
    proc_root: str = "/proc"
    min_interval: float = 1.0
    max_interval: float = 300.0
    session_ttl_seconds: int = 1800
    max_sessions: int = 64
    # 同轮合并：到点相近（差距不超过该值）的会话合在一轮做第二次采样，
    # 共同祖先的 cpu.stat 只读一次。会话的最大额外等待即为此值；0 表示不合并。
    batch_max_extra_wait_seconds: float = 2.0

    def validate_interval(self, interval: float) -> float:
        if not isinstance(interval, (int, float)) or interval != interval:  # NaN 检查
            raise ValueError("采样间隔必须是数字")
        if interval < self.min_interval or interval > self.max_interval:
            raise ValueError(
                f"采样间隔需在 {self.min_interval:g}~{self.max_interval:g} 秒之间"
            )
        return float(interval)


def load_settings() -> Settings:
    return Settings(
        cgroup_root=_root_env("CGROUP_ROOT", "/sys/fs/cgroup"),
        proc_root=_root_env("PROC_ROOT", "/proc"),
        min_interval=_float_env("SAMPLE_MIN_INTERVAL", 1.0),
        max_interval=_float_env("SAMPLE_MAX_INTERVAL", 300.0),
        session_ttl_seconds=_int_env("SESSION_TTL_SECONDS", 1800),
        max_sessions=_int_env("MAX_SESSIONS", 64),
        batch_max_extra_wait_seconds=_float_env("SAMPLE_BATCH_MAX_EXTRA_WAIT", 2.0),
    )

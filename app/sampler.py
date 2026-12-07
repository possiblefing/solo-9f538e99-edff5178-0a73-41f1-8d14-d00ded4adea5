"""一次完整采样：进程身份 + cgroup v2 逐级快照。"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone

from . import cgroup as cg
from .config import Settings
from .procfs import ProcessIdentity, read_cgroup_v2_path, read_process_identity


@dataclass
class Sample:
    pid: int
    captured_at: str
    monotonic: float
    process: ProcessIdentity
    cgroup_path: str
    levels: list[cg.LevelSample]  # 叶子组在前，根组在最后


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def take_sample(settings: Settings, pid: int) -> Sample:
    """同步执行一次采样（文件 IO 很快；由调用方放到线程池）。"""
    process = read_process_identity(settings.proc_root, pid)
    cgroup_path = cg.normalize_cg_path(read_cgroup_v2_path(settings.proc_root, pid))
    chain = cg.chain_leaf_to_root(cgroup_path)
    levels = [cg.sample_level(settings.cgroup_root, path) for path in chain]
    return Sample(
        pid=pid,
        captured_at=_now_iso(),
        monotonic=time.monotonic(),
        process=process,
        cgroup_path=cgroup_path,
        levels=levels,
    )

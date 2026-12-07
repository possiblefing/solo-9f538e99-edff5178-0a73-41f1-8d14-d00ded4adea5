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


def take_sample(settings: Settings, pid: int, stats: cg.ReadStats | None = None) -> Sample:
    """同步执行一次采样（文件 IO 很快；由调用方放到线程池）。"""
    process = read_process_identity(settings.proc_root, pid)
    cgroup_path = cg.normalize_cg_path(read_cgroup_v2_path(settings.proc_root, pid))
    chain = cg.chain_leaf_to_root(cgroup_path)
    levels = [cg.sample_level(settings.cgroup_root, path, stats) for path in chain]
    return Sample(
        pid=pid,
        captured_at=_now_iso(),
        monotonic=time.monotonic(),
        process=process,
        cgroup_path=cgroup_path,
        levels=levels,
    )


def read_process_and_chain(
    settings: Settings, pid: int
) -> tuple[ProcessIdentity, str, list[str]]:
    """只读进程身份与 cgroup 链（不同步采样各级）。

    同轮合并的第二次采样里，每个会话先各自完成这一步（进程身份与组路径
    必须逐会话核对），随后链上的**共同祖先级**全轮只读一次、各级配额与
    身份按路径共享，私有级再各自读取。
    """
    process = read_process_identity(settings.proc_root, pid)
    cgroup_path = cg.normalize_cg_path(read_cgroup_v2_path(settings.proc_root, pid))
    chain = cg.chain_leaf_to_root(cgroup_path)
    return process, cgroup_path, chain


def build_sample(
    pid: int,
    process: ProcessIdentity,
    cgroup_path: str,
    chain: list[str],
    levels_by_path: dict[str, cg.LevelSample],
    monotonic: float,
) -> Sample:
    """由预先读好的各级快照（共享级 + 私有级）组装一个会话的样本。"""
    return Sample(
        pid=pid,
        captured_at=_now_iso(),
        monotonic=monotonic,
        process=process,
        cgroup_path=cgroup_path,
        levels=[levels_by_path[path] for path in chain],
    )

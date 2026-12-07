"""Linux cgroup v2 只读探测。

职责：

* 把 ``/proc/<pid>/cgroup`` 中的 ``0::/path`` 解析为 cgroup 相对路径；
* 沿进程所在组向上构造逐级链（叶子组在前，根组在最后）；
* 读取每一级内核提供的 ``cpu.max``（配额）与 ``cpu.stat``（计数，
  其中 ``nr_throttled`` 即“发生限流的周期数”）；
* 用 cgroup 目录的 ``(st_dev, st_ino)`` 作为组身份——同名目录被删除并
  重建后路径不变，但 inode 会变化，这是识别“同名组重建”的关键。

本模块严格只读，不创建、不修改任何 cgroup 文件。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

# include/uapi/linux/magic.h: CGROUP2_SUPER_MAGIC（仅作文档参考；
# 运行时通过 /proc/mounts 的文件系统类型判断，避免依赖高版本 Python 的 os.statfs）
CGROUP2_SUPER_MAGIC = 0x63677270

CPU_STAT_KEYS = (
    "usage_usec",
    "user_usec",
    "system_usec",
    "nr_periods",
    "nr_throttled",
    "throttled_usec",
    "nr_bursts",
    "burst_usec",
)


class CgroupError(Exception):
    """cgroup 探测相关错误的基类。"""


@dataclass(frozen=True)
class CgroupIdentity:
    """cgroup 组身份：内核路径 + 目录 inode（同路径重建后 inode 改变）。"""

    path: str
    dev: int
    ino: int

    def signature(self) -> tuple[str, int, int]:
        return (self.path, self.dev, self.ino)


@dataclass(frozen=True)
class CpuQuota:
    """``cpu.max`` 的解析结果。

    cgroup v2 的 ``cpu.max`` 形如 ``"$MAX $PERIOD"``：

    * ``max 100000`` 表示无配额（unlimited）；
    * ``100000 100000`` 表示每 100000us 周期最多 100000us CPU，即 1 核；
    * ``200000 100000`` 即 2 核。
    """

    raw: str
    quota_us: int | None
    period_us: int
    available: bool

    @property
    def unlimited(self) -> bool:
        return self.available and self.quota_us is None

    @property
    def effective_cpus(self) -> float | None:
        if not self.available or self.quota_us is None or self.period_us <= 0:
            return None
        return round(self.quota_us / self.period_us, 4)

    @property
    def signature(self) -> str:
        """用于两次采样间配额一致性比较的指纹。"""
        return self.raw if self.available else "<cpu.max absent>"


@dataclass
class CpuStat:
    """``cpu.stat`` 键值计数（内核按整组递归口径维护，见 README 说明）。"""

    values: dict[str, int] = field(default_factory=dict)
    available: bool = False

    def get(self, key: str) -> int | None:
        return self.values.get(key)

    def snapshot(self, keys: tuple[str, ...] = CPU_STAT_KEYS) -> dict[str, int]:
        return {k: self.values[k] for k in keys if k in self.values}


@dataclass
class LevelSample:
    """链上某一级在一次采样中的完整快照。"""

    path: str
    identity: CgroupIdentity | None
    quota: CpuQuota
    stat: CpuStat
    stat_local: CpuStat | None = None
    error: str | None = None


def normalize_cg_path(path: str) -> str:
    """把内核 cgroup 路径规范化为以 ``/`` 开头、无重复斜杠的形式；根为 ``/``。"""
    if not path:
        return "/"
    if not path.startswith("/"):
        path = "/" + path
    parts = [part for part in path.split("/") if part not in ("", ".")]
    return "/" + "/".join(parts) if parts else "/"


def cgroup_dir_abs(cg_root: str, cg_path: str) -> str:
    """cgroup 相对路径 -> CGROUP_ROOT 下的绝对目录。"""
    rel = normalize_cg_path(cg_path).strip("/")
    return cg_root if not rel else os.path.join(cg_root, *rel.split("/"))


def chain_leaf_to_root(cg_path: str) -> list[str]:
    """返回从进程所在组（叶子）到根组的路径列表，例如
    ``/a/b/c`` -> ``['/a/b/c', '/a/b', '/a', '/']``。
    """
    path = normalize_cg_path(cg_path)
    if path == "/":
        return ["/"]
    parts = path.strip("/").split("/")
    chain = [path]
    for depth in range(len(parts) - 1, 0, -1):
        chain.append("/" + "/".join(parts[:depth]))
    chain.append("/")
    return chain


def is_cgroup_v2_root(cg_root: str) -> bool:
    """粗略判断挂载根是否为 cgroup v2（存在 cgroup.controllers）。"""
    return os.path.isfile(os.path.join(cg_root, "cgroup.controllers"))


def cgroup_fs_type(cg_root: str) -> str | None:
    """返回 cg_root 所在挂载的文件系统类型（如 ``cgroup2``）；无法判断时 None。

    通过解析 ``/proc/mounts`` 并取覆盖该路径的最长挂载点。
    """
    try:
        with open("/proc/mounts", "r", encoding="utf-8") as handle:
            mount_entries = []
            for line in handle:
                parts = line.split()
                if len(parts) >= 3:
                    mount_point = parts[1].replace("\\040", " ")
                    mount_entries.append((mount_point, parts[2]))
    except OSError:
        return None

    best: tuple[str, str] | None = None
    for mount_point, fstype in mount_entries:
        if mount_point == "/":
            matches = True
        else:
            base = mount_point.rstrip("/")
            matches = cg_root == mount_point or cg_root.startswith(base + "/")
        if matches and (best is None or len(mount_point) > len(best[0])):
            best = (mount_point, fstype)
    return best[1] if best is not None else None


def read_text(path: str) -> str | None:
    """读取小文本文件；不存在或不可读时返回 None（调用方按可用性处理）。"""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return None


def parse_cpu_max(raw: str | None) -> CpuQuota:
    if raw is None or raw == "":
        return CpuQuota(raw="<absent>", quota_us=None, period_us=100_000, available=False)
    tokens = raw.split()
    if len(tokens) < 2:
        return CpuQuota(raw=raw, quota_us=None, period_us=100_000, available=False)
    quota_token, period_token = tokens[0], tokens[1]
    try:
        period_us = int(period_token)
    except ValueError:
        period_us = 100_000
    if quota_token == "max":
        return CpuQuota(raw=raw, quota_us=None, period_us=period_us, available=True)
    try:
        quota_us = int(quota_token)
    except ValueError:
        return CpuQuota(raw=raw, quota_us=None, period_us=period_us, available=False)
    return CpuQuota(raw=raw, quota_us=quota_us, period_us=period_us, available=True)


def parse_cpu_stat(raw: str | None) -> CpuStat:
    if raw is None:
        return CpuStat(available=False)
    values: dict[str, int] = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        tokens = line.split()
        if len(tokens) < 2:
            continue
        try:
            values[tokens[0]] = int(tokens[1])
        except ValueError:
            continue
    return CpuStat(values=values, available=bool(values))


def read_identity(cg_root: str, cg_path: str) -> CgroupIdentity:
    path = normalize_cg_path(cg_path)
    st = os.stat(cgroup_dir_abs(cg_root, path))
    return CgroupIdentity(path=path, dev=st.st_dev, ino=st.st_ino)


def sample_level(cg_root: str, cg_path: str) -> LevelSample:
    """采样链上一级：身份 + 配额 + cpu.stat（含可选的 cpu.stat.local）。"""
    path = normalize_cg_path(cg_path)
    try:
        identity = read_identity(cg_root, path)
    except OSError as exc:
        return LevelSample(
            path=path,
            identity=None,
            quota=parse_cpu_max(None),
            stat=CpuStat(available=False),
            stat_local=None,
            error=f"无法 stat cgroup 目录 {cgroup_dir_abs(cg_root, path)}: {exc}",
        )

    abs_dir = cgroup_dir_abs(cg_root, path)
    quota = parse_cpu_max(read_text(os.path.join(abs_dir, "cpu.max")))
    stat = parse_cpu_stat(read_text(os.path.join(abs_dir, "cpu.stat")))
    local_raw = read_text(os.path.join(abs_dir, "cpu.stat.local"))
    stat_local = parse_cpu_stat(local_raw) if local_raw is not None else None
    return LevelSample(
        path=path,
        identity=identity,
        quota=quota,
        stat=stat,
        stat_local=stat_local,
        error=None if stat.available else "cpu.stat 不可读或为空（该级可能未启用 cpu 控制器）",
    )

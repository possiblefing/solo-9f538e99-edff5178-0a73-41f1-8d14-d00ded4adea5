"""procfs 读取：宿主 PID 的进程身份与 cgroup v2 归属。

``PROC_ROOT`` 通常是 ``/proc``；在 Docker 部署中可指向只读挂载的
宿主 proc（``/host/proc``），此时传入的 PID 就是**宿主 PID**。

进程身份用 ``/proc/<pid>/stat`` 中的 ``starttime``（字段 22，单位
clock tick，自启动以来）配合 PID 标识同一个进程实例——PID 被回收后
starttime 几乎必然不同，从而识别“目标进程已重建”。
"""

from __future__ import annotations

import os
from dataclasses import dataclass


class ProcessNotFoundError(Exception):
    """PID 不存在或其 proc 目录不可读。"""


class CgroupV2PathMissingError(Exception):
    """进程的 cgroup 文件中没有 ``0::``（cgroup v2）条目。"""


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    starttime_ticks: int
    comm: str
    exe: str | None
    cmdline: str | None

    def signature(self) -> tuple[int, int]:
        return (self.pid, self.starttime_ticks)


def proc_pid_dir(proc_root: str, pid: int) -> str:
    return os.path.join(proc_root, str(pid))


def read_process_identity(proc_root: str, pid: int) -> ProcessIdentity:
    pid_dir = proc_pid_dir(proc_root, pid)
    stat_path = os.path.join(pid_dir, "stat")
    try:
        with open(stat_path, "r", encoding="utf-8") as handle:
            data = handle.read()
    except FileNotFoundError as exc:
        raise ProcessNotFoundError(f"宿主 PID {pid} 不存在（{stat_path} 不存在）") from exc
    except OSError as exc:
        raise ProcessNotFoundError(f"无法读取 {stat_path}: {exc}") from exc

    # comm 被括号包围且本身可能含空格/括号，取第一个 '(' 与最后一个 ')'。
    open_paren = data.find("(")
    close_paren = data.rfind(")")
    if open_paren >= 0 and close_paren > open_paren:
        comm = data[open_paren + 1 : close_paren]
        after_comm = data[close_paren + 2 :]  # 跳过 ") "
    else:
        comm = str(pid)
        after_comm = data.split(" ", 1)[1] if " " in data else ""

    fields = after_comm.split()
    # fields[0] 是 state（/proc/<pid>/stat 字段 3）；
    # starttime 是字段 22 -> 下标 22 - 3 = 19。
    try:
        starttime = int(fields[19])
    except (IndexError, ValueError):
        starttime = -1

    exe: str | None = None
    try:
        exe = os.readlink(os.path.join(pid_dir, "exe"))
    except OSError:
        exe = None

    cmdline: str | None = None
    try:
        with open(os.path.join(pid_dir, "cmdline"), "rb") as handle:
            raw = handle.read().replace(b"\x00", b" ").decode("utf-8", "replace").strip()
        cmdline = raw or None
    except OSError:
        cmdline = None

    return ProcessIdentity(
        pid=pid,
        starttime_ticks=starttime,
        comm=comm,
        exe=exe,
        cmdline=cmdline,
    )


def read_cgroup_v2_path(proc_root: str, pid: int) -> str:
    """返回 ``0::`` 之后的 cgroup 相对路径（根为 ``/``）。"""
    cgroup_file = os.path.join(proc_pid_dir(proc_root, pid), "cgroup")
    try:
        with open(cgroup_file, "r", encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except FileNotFoundError as exc:
        raise ProcessNotFoundError(f"宿主 PID {pid} 不存在或无法读取 {cgroup_file}") from exc
    except OSError as exc:
        raise ProcessNotFoundError(f"无法读取 {cgroup_file}: {exc}") from exc

    for line in lines:
        if line.startswith("0::"):
            path = line[3:].strip()
            return path or "/"

    raise CgroupV2PathMissingError(
        f"PID {pid} 的 cgroup 文件中没有 cgroup v2（0::）条目，本工具仅支持 cgroup v2 "
        f"统一层级；实际内容前 5 行: {lines[:5]!r}"
    )

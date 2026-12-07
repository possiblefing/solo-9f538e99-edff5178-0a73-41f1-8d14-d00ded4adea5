"""测试用的假 cgroup v2 / proc 文件系统构造器。

所有“内核提供”的文件都是临时目录里的普通文件；读取代码只依赖文件内容与
目录 inode，因此可以精确构造身份变化、配额变化与计数差值。
"""

from __future__ import annotations

import os
from pathlib import Path

from app.config import Settings


class FakeFS:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp = Path(tmp_path)
        self.cg_root = self.tmp / "cgroup"
        self.proc_root = self.tmp / "proc"
        self.cg_root.mkdir(parents=True, exist_ok=True)
        self.proc_root.mkdir(parents=True, exist_ok=True)
        # 让假根看起来像 cgroup v2 根。
        (self.cg_root / "cgroup.controllers").write_text(
            "cpuset cpu io memory pids\n", encoding="utf-8"
        )

    def cg_dir(self, cg_path: str) -> Path:
        rel = cg_path.strip("/")
        path = self.cg_root if not rel else self.cg_root.joinpath(*rel.split("/"))
        path.mkdir(parents=True, exist_ok=True)
        return path

    def write_cpu_max(self, cg_path: str, raw: str) -> Path:
        path = self.cg_dir(cg_path) / "cpu.max"
        path.write_text(raw + "\n", encoding="utf-8")
        return path

    def write_cpu_stat(self, cg_path: str, **values: int) -> Path:
        path = self.cg_dir(cg_path) / "cpu.stat"
        lines = [f"{key} {value}" for key, value in values.items()]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def stat_defaults(self, cg_path: str, **overrides: int) -> None:
        values = {
            "usage_usec": 1_000_000,
            "user_usec": 800_000,
            "system_usec": 200_000,
            "nr_periods": 1000,
            "nr_throttled": 0,
            "throttled_usec": 0,
            "nr_bursts": 0,
            "burst_usec": 0,
        }
        values.update(overrides)
        self.write_cpu_stat(cg_path, **values)

    def write_proc(self, pid: int, cg_path: str, starttime: int = 1234567,
                   comm: str = "fake_app") -> None:
        pdir = self.proc_root / str(pid)
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "cgroup").write_text(f"0::{cg_path}\n", encoding="utf-8")
        fields = ["R"] + ["0"] * 49
        fields[19] = str(starttime)  # /proc/<pid>/stat 字段 22 starttime
        (pdir / "stat").write_text(
            f"{pid} ({comm}) " + " ".join(fields) + "\n", encoding="utf-8"
        )
        (pdir / "cmdline").write_bytes(comm.encode() + b"\x00--worker\x00")
        exe = pdir / "exe"
        if not exe.exists():
            try:
                exe.symlink_to("/bin/true")
            except OSError:
                pass

    def rewrite_proc_starttime(self, pid: int, starttime: int, comm: str = "fake_app") -> None:
        self.write_proc(pid, self._cg_path_of(pid), starttime=starttime, comm=comm)

    def _cg_path_of(self, pid: int) -> str:
        text = (self.proc_root / str(pid) / "cgroup").read_text(encoding="utf-8")
        return text.strip().split("::", 1)[1]

    def rebuild_same_name(self, cg_path: str, cpu_max_raw: str | None = None,
                          stat_values: dict | None = None) -> int:
        """删除同名组并重建（路径不变、inode 改变），返回新 inode。

        旧目录改名为 ``<path>.old`` 保留（模拟旧 cgroup 已销毁的事实：
        新目录是全新 inode）。
        """
        old = self.cg_dir(cg_path)
        old_ino = old.stat().st_ino
        backup = old.with_name(old.name + f".old-{old_ino}")
        os.rename(old, backup)
        new = self.cg_dir(cg_path)  # 重新 mkdir
        if cpu_max_raw is not None:
            self.write_cpu_max(cg_path, cpu_max_raw)
        if stat_values is not None:
            self.write_cpu_stat(cg_path, **stat_values)
        return new.stat().st_ino

    def settings(self, **overrides) -> Settings:
        base = dict(
            cgroup_root=str(self.cg_root),
            proc_root=str(self.proc_root),
            min_interval=0.1,
            max_interval=10.0,
            session_ttl_seconds=60,
            max_sessions=32,
            # 测试默认给一个很小的额外等待上限，除专门测试合并的用例外，
            # 各会话到点即执行（行为与未合并一致）。
            batch_max_extra_wait_seconds=0.05,
        )
        base.update(overrides)
        return Settings(**base)

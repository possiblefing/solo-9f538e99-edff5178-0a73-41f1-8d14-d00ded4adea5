"""cgroup/proc 读取与解析的单元测试（临时假文件系统）。"""

from __future__ import annotations

import pytest

from app import cgroup as cg
from app.procfs import (
    CgroupV2PathMissingError,
    ProcessNotFoundError,
    read_cgroup_v2_path,
    read_process_identity,
)
from tests.fakefs import FakeFS


def test_normalize_and_chain():
    assert cg.normalize_cg_path("") == "/"
    assert cg.normalize_cg_path("/") == "/"
    assert cg.normalize_cg_path("a/b/") == "/a/b"
    assert cg.normalize_cg_path("//a//b/./c") == "/a/b/c"
    assert cg.chain_leaf_to_root("/") == ["/"]
    assert cg.chain_leaf_to_root("/a/b/c") == ["/a/b/c", "/a/b", "/a", "/"]


def test_parse_cpu_max():
    unlimited = cg.parse_cpu_max("max 100000")
    assert unlimited.available and unlimited.unlimited
    assert unlimited.quota_us is None and unlimited.effective_cpus is None

    two_cores = cg.parse_cpu_max("200000 100000")
    assert two_cores.quota_us == 200_000 and two_cores.period_us == 100_000
    assert two_cores.effective_cpus == 2.0

    one_core_burst_period = cg.parse_cpu_max("50000 50000")
    assert one_core_burst_period.effective_cpus == 1.0

    absent = cg.parse_cpu_max(None)
    assert not absent.available and absent.signature == "<cpu.max absent>"


def test_parse_cpu_stat():
    stat = cg.parse_cpu_stat(
        "usage_usec 123\nnr_periods 10\nnr_throttled 3\nthrottled_usec 456\n"
    )
    assert stat.available
    assert stat.get("nr_throttled") == 3
    assert stat.snapshot()["throttled_usec"] == 456
    assert cg.parse_cpu_stat(None).available is False


def test_sample_level_identity_and_quota(fakefs: FakeFS):
    fakefs.write_cpu_max("/demo/leaf", "100000 100000")
    fakefs.stat_defaults("/demo/leaf", nr_throttled=9)
    level = cg.sample_level(str(fakefs.cg_root), "/demo/leaf")
    assert level.path == "/demo/leaf"
    assert level.identity is not None
    assert level.identity.ino == fakefs.cg_dir("/demo/leaf").stat().st_ino
    assert level.quota.quota_us == 100_000
    assert level.stat.get("nr_throttled") == 9
    assert level.error is None


def test_sample_missing_level_records_error(fakefs: FakeFS):
    level = cg.sample_level(str(fakefs.cg_root), "/does/not/exist")
    assert level.identity is None
    assert level.error is not None
    assert not level.quota.available


def test_rebuild_changes_inode_but_keeps_path(fakefs: FakeFS):
    fakefs.write_cpu_max("/svc/app", "100000 100000")
    old_ino = cg.read_identity(str(fakefs.cg_root), "/svc/app").ino
    new_ino = fakefs.rebuild_same_name("/svc/app", cpu_max_raw="100000 100000")
    assert new_ino != old_ino
    identity = cg.read_identity(str(fakefs.cg_root), "/svc/app")
    assert identity.path == "/svc/app" and identity.ino == new_ino


def test_read_process_identity_and_cgroup(fakefs: FakeFS):
    fakefs.write_proc(4242, "/demo/leaf", starttime=999, comm="my_app")
    proc = read_process_identity(str(fakefs.proc_root), 4242)
    assert proc.pid == 4242 and proc.starttime_ticks == 999 and proc.comm == "my_app"
    assert proc.exe == "/bin/true"
    assert "my_app" in (proc.cmdline or "")
    assert read_cgroup_v2_path(str(fakefs.proc_root), 4242) == "/demo/leaf"


def test_process_not_found(fakefs: FakeFS):
    with pytest.raises(ProcessNotFoundError):
        read_process_identity(str(fakefs.proc_root), 99999)
    with pytest.raises(ProcessNotFoundError):
        read_cgroup_v2_path(str(fakefs.proc_root), 99999)


def test_missing_v2_entry(fakefs: FakeFS):
    pdir = fakefs.proc_root / "7"
    pdir.mkdir(parents=True)
    (pdir / "cgroup").write_text("12:cpu,cpuacct:/old/style\n", encoding="utf-8")
    with pytest.raises(CgroupV2PathMissingError):
        read_cgroup_v2_path(str(fakefs.proc_root), 7)

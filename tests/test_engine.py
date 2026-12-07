"""比对引擎测试：祖先限流定位、同名重建、配额/身份不一致。"""

from __future__ import annotations

import pytest

from app.engine import evaluate
from app.sampler import take_sample
from tests.fakefs import FakeFS


def _setup_ancestor_only(fakefs: FakeFS, pid: int = 1001):
    fakefs.write_cpu_max("/cgdoctor-demo-ancestor", "100000 100000")
    fakefs.write_cpu_max("/cgdoctor-demo-ancestor/worker", "max 100000")
    fakefs.stat_defaults("/cgdoctor-demo-ancestor", nr_periods=2000, nr_throttled=0)
    fakefs.stat_defaults("/cgdoctor-demo-ancestor/worker", nr_periods=2000, nr_throttled=0)
    fakefs.write_proc(pid, "/cgdoctor-demo-ancestor/worker", starttime=111)
    return "/cgdoctor-demo-ancestor", "/cgdoctor-demo-ancestor/worker"


def test_ancestor_only_throttling_attributed_to_ancestor(fakefs: FakeFS):
    anc, leaf = _setup_ancestor_only(fakefs)
    settings = fakefs.settings()
    s1 = take_sample(settings, 1001)

    # 模拟窗口内：祖先整组被限流 12 个周期；叶子自身无限流。
    fakefs.write_cpu_stat(
        anc, usage_usec=5_000_000, user_usec=4_000_000, system_usec=1_000_000,
        nr_periods=2080, nr_throttled=12, throttled_usec=1_080_000,
        nr_bursts=0, burst_usec=0,
    )
    fakefs.write_cpu_stat(
        leaf, usage_usec=4_000_000, user_usec=3_200_000, system_usec=800_000,
        nr_periods=2080, nr_throttled=0, throttled_usec=0, nr_bursts=0, burst_usec=0,
    )
    s2 = take_sample(settings, 1001)

    report = evaluate(s1, s2, 8.0)
    assert report.retest_required is False
    assert report.status == "ok"
    assert report.throttled_levels == [anc]
    assert report.primary_level == anc

    leaf_view = next(lv for lv in report.levels if lv.path == leaf)
    anc_view = next(lv for lv in report.levels if lv.path == anc)
    assert leaf_view.throttle_count == 0
    assert leaf_view.throttled_in_window is False
    assert anc_view.throttle_count == 12
    assert anc_view.delta.throttled_usec == 1_080_000
    assert anc_view.delta.nr_periods == 80
    assert anc_view.throttled_period_ratio == pytest.approx(12 / 80)
    assert anc_view.count_scope == "cgroup_whole_group"
    assert "整组" in anc_view.accounting_note
    assert "祖先" in report.summary and leaf in report.summary
    assert report.counting_note  # 顶层口径说明存在


def test_same_name_rebuild_detected_by_inode(fakefs: FakeFS):
    cg_path = "/cgdoctor-rebuild/app"
    fakefs.write_cpu_max(cg_path, "100000 100000")
    fakefs.stat_defaults(cg_path, nr_throttled=0)
    fakefs.write_proc(1002, cg_path, starttime=222)
    settings = fakefs.settings()

    s1 = take_sample(settings, 1002)
    old_ino = s1.levels[0].identity.ino

    new_ino = fakefs.rebuild_same_name(
        cg_path,
        cpu_max_raw="100000 100000",  # 配额刻意保持一致
        stat_values={
            "usage_usec": 1_000_000, "user_usec": 800_000, "system_usec": 200_000,
            "nr_periods": 3000, "nr_throttled": 0, "throttled_usec": 0,
            "nr_bursts": 0, "burst_usec": 0,
        },
    )
    assert new_ino != old_ino

    s2 = take_sample(settings, 1002)
    report = evaluate(s1, s2, 8.0)
    assert report.retest_required is True
    codes = {m.code for m in report.mismatches}
    assert "group_identity_changed" in codes
    assert "process_identity_changed" not in codes
    assert "quota_changed" not in codes
    mm = next(m for m in report.mismatches if m.code == "group_identity_changed")
    assert mm.level_path == cg_path
    assert mm.expected["ino"] == old_ino and mm.actual["ino"] == new_ino
    assert "重测" in report.advice


def test_quota_change_triggers_retest(fakefs: FakeFS):
    cg_path = "/svc/app"
    fakefs.write_cpu_max(cg_path, "200000 100000")
    fakefs.stat_defaults(cg_path)
    fakefs.write_proc(1003, cg_path, starttime=333)
    settings = fakefs.settings()
    s1 = take_sample(settings, 1003)

    fakefs.write_cpu_max(cg_path, "100000 100000")  # 配额被改小
    fakefs.stat_defaults(cg_path)
    s2 = take_sample(settings, 1003)

    report = evaluate(s1, s2, 5.0)
    assert report.retest_required
    assert any(m.code == "quota_changed" and m.level_path == cg_path
               for m in report.mismatches)


def test_process_recycled_starttime_change(fakefs: FakeFS):
    cg_path = "/svc/app"
    fakefs.write_cpu_max(cg_path, "max 100000")
    fakefs.stat_defaults(cg_path)
    fakefs.write_proc(1004, cg_path, starttime=100)
    settings = fakefs.settings()
    s1 = take_sample(settings, 1004)

    # 同一 PID 被新进程复用：starttime 变化（cgroup 路径相同、inode 相同）
    fakefs.write_proc(1004, cg_path, starttime=999, comm="new_process")
    s2 = take_sample(settings, 1004)

    report = evaluate(s1, s2, 5.0)
    assert report.retest_required
    assert any(m.code == "process_identity_changed" for m in report.mismatches)


def test_chain_depth_change(fakefs: FakeFS):
    fakefs.write_cpu_max("/a/b/c", "max 100000")
    fakefs.stat_defaults("/a/b/c")
    fakefs.write_proc(1005, "/a/b/c", starttime=444)
    settings = fakefs.settings()
    s1 = take_sample(settings, 1005)

    # 进程被迁移到更浅的组
    fakefs.write_cpu_max("/a/b", "max 100000")
    fakefs.stat_defaults("/a/b")
    fakefs.write_proc(1005, "/a/b", starttime=444)
    s2 = take_sample(settings, 1005)

    report = evaluate(s1, s2, 5.0)
    assert report.retest_required
    assert any(m.code in ("hierarchy_depth_changed", "group_path_changed")
               for m in report.mismatches)


def test_no_throttling_window(fakefs: FakeFS):
    cg_path = "/svc/app"
    fakefs.write_cpu_max(cg_path, "400000 100000")  # 4 核，负载很低
    fakefs.stat_defaults(cg_path, nr_periods=100, nr_throttled=0)
    fakefs.write_proc(1006, cg_path, starttime=555)
    settings = fakefs.settings()
    s1 = take_sample(settings, 1006)
    fakefs.stat_defaults(cg_path, nr_periods=180, nr_throttled=0, usage_usec=2_000_000)
    s2 = take_sample(settings, 1006)
    report = evaluate(s1, s2, 0.8)
    assert not report.retest_required
    assert report.primary_level is None
    assert "未观察到 CPU 限流" in report.summary

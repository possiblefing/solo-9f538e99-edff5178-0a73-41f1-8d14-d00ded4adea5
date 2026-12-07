"""两次采样比对与限流定位。

比对原则（任一不一致都要求重测）：

1. 进程身份：PID + ``starttime``（防止 PID 回收/进程重建）；
2. 进程所属组：链首（叶子组）的路径 + ``(dev, ino)``；
3. 链上每一级组：路径 + ``(dev, ino)``（识别同名 cgroup 重建）；
4. 链上每一级配额：``cpu.max`` 原始指纹（识别配额被调整）；
5. 链的级数/顺序、计数器单调性等数据完整性。

全部一致时才计算各级 ``nr_throttled`` 差值并给出限流定位；否则输出
``retest_required`` 与逐条 mismatch，由 API 明确提示重新测试。
"""

from __future__ import annotations

from typing import Any

from . import cgroup as cg
from .sampler import Sample
from .schemas import (
    CounterDelta,
    DiagnosisReport,
    LevelView,
    MismatchView,
    QuotaView,
    SampleView,
)

COUNTING_NOTE = (
    "cgroup v2 的 cpu.stat 由内核按 cgroup 层级递归维护：该级 nr_throttled、"
    "throttled_usec 等计数是**整个组**（本组内全部进程以及所有子组）在窗口内的合计，"
    "不是只统计目标 PID。尤其是祖先组上的限流计数，必须按“整组口径”理解——"
    "它说明该祖先配额约束了其下整棵子树。"
)

PROCESS_GROUP_NOTE = (
    "进程直接所属组（叶子级）；其 cpu.stat 同样覆盖该组内全部线程/进程，"
    "若组内还有其他负载，计数也包含它们。"
)
ANCESTOR_NOTE = (
    "祖先组：计数按整组统计，包含该组下所有子组与进程；该级出现新增限流，"
    "表示是这一级的 cpu.max 配额在约束整棵子树。"
)
ROOT_NOTE = (
    "cgroup v2 根组；计数覆盖整棵层级（在宿主上即所有未被其他根视图隔离的任务），"
    "按整组（全机口径）统计。"
)

_DELTA_KEYS = (
    "usage_usec",
    "user_usec",
    "system_usec",
    "nr_periods",
    "nr_throttled",
    "throttled_usec",
    "nr_bursts",
    "burst_usec",
)


def quota_view(quota: cg.CpuQuota) -> QuotaView:
    return QuotaView(
        raw=quota.raw,
        available=quota.available,
        unlimited=quota.unlimited,
        quota_us=quota.quota_us,
        period_us=quota.period_us,
        effective_cpus=quota.effective_cpus,
    )


def sample_to_view(sample: Sample) -> SampleView:
    from .schemas import LevelSnapshotView, ProcessView

    return SampleView(
        captured_at=sample.captured_at,
        monotonic=sample.monotonic,
        pid=sample.pid,
        process=ProcessView(
            pid=sample.process.pid,
            starttime_ticks=sample.process.starttime_ticks,
            comm=sample.process.comm,
            exe=sample.process.exe,
            cmdline=sample.process.cmdline,
        ),
        cgroup_path=sample.cgroup_path,
        levels=[
            LevelSnapshotView(
                path=level.path,
                dev=level.identity.dev if level.identity else None,
                ino=level.identity.ino if level.identity else None,
                quota=quota_view(level.quota),
                counters=level.stat.snapshot(),
                counters_local=(
                    level.stat_local.snapshot() if level.stat_local is not None else None
                ),
                error=level.error,
            )
            for level in sample.levels
        ],
    )


def _delta(first: dict[str, int], second: dict[str, int]) -> CounterDelta:
    values: dict[str, int | None] = {}
    for key in _DELTA_KEYS:
        if key in first and key in second:
            values[key] = second[key] - first[key]
        else:
            values[key] = None
    return CounterDelta(**values)


def _role_for(depth: int, total: int) -> str:
    if depth == 0:
        return "process_group"
    if depth == total - 1:
        return "root"
    return "ancestor"


def _role_cn(role: str) -> str:
    return {
        "process_group": "进程所在组",
        "ancestor": "祖先组",
        "root": "根组",
    }[role]


def _accounting_note(role: str) -> str:
    if role == "process_group":
        return PROCESS_GROUP_NOTE
    if role == "root":
        return ROOT_NOTE
    return ANCESTOR_NOTE


def _mismatch(
    code: str,
    message: str,
    level_path: str | None = None,
    expected: Any = None,
    actual: Any = None,
) -> MismatchView:
    return MismatchView(
        code=code, level_path=level_path, message=message, expected=expected, actual=actual
    )


def evaluate(first: Sample, second: Sample, requested_interval: float) -> DiagnosisReport:
    """比对两份采样并生成报告。"""
    mismatches: list[MismatchView] = []
    elapsed = max(0.0, second.monotonic - first.monotonic)

    # ---- 1. 进程身份 -----------------------------------------------------
    p1, p2 = first.process, second.process
    if p1.starttime_ticks < 0 or p2.starttime_ticks < 0:
        mismatches.append(
            _mismatch(
                "process_identity_unreadable",
                f"无法读取 PID {first.pid} 的 starttime（/proc/<pid>/stat 解析失败），"
                "进程身份无法确认，请重测。",
            )
        )
    elif p1.signature() != p2.signature():
        mismatches.append(
            _mismatch(
                "process_identity_changed",
                f"进程身份对不上：第 1 次采样 PID={p1.pid}、starttime={p1.starttime_ticks}"
                f"（comm={p1.comm!r}）；第 2 次 PID={p2.pid}、starttime={p2.starttime_ticks}"
                f"（comm={p2.comm!r}）。PID 可能已被回收，或目标进程在两次采样之间被重建。",
                expected={"pid": p1.pid, "starttime_ticks": p1.starttime_ticks, "comm": p1.comm},
                actual={"pid": p2.pid, "starttime_ticks": p2.starttime_ticks, "comm": p2.comm},
            )
        )

    # ---- 2/3/4. 逐级路径、身份、配额 --------------------------------------
    l1, l2 = first.levels, second.levels
    if len(l1) != len(l2):
        mismatches.append(
            _mismatch(
                "hierarchy_depth_changed",
                f"cgroup 层级级数对不上：第 1 次为 {len(l1)} 级，第 2 次为 {len(l2)} 级；"
                "进程可能被迁移到了不同深度的组，或层级被重建。",
                expected={"depth": len(l1), "paths": [x.path for x in l1]},
                actual={"depth": len(l2), "paths": [x.path for x in l2]},
            )
        )

    pair_count = min(len(l1), len(l2))
    for i in range(pair_count):
        a, b = l1[i], l2[i]
        role = _role_for(i, max(len(l1), len(l2)))

        if a.path != b.path:
            mismatches.append(
                _mismatch(
                    "group_path_changed",
                    f"第 {i} 级（{_role_cn(role)}）路径对不上：{a.path!r} -> {b.path!r}。",
                    level_path=a.path,
                    expected=a.path,
                    actual=b.path,
                )
            )

        if a.identity is None or b.identity is None:
            mismatches.append(
                _mismatch(
                    "group_identity_unreadable",
                    f"第 {i} 级 {a.path} 的 cgroup 目录身份无法读取"
                    f"（第一次 error={a.error}；第二次 error={b.error}），无法确认是同一个组，请重测。",
                    level_path=a.path,
                )
            )
        elif a.identity.signature() != b.identity.signature():
            same_name = a.path == b.path
            hint = "路径名相同但 inode 不同，说明同名 cgroup 被删除后重建（或被替换）。" if same_name else ""
            mismatches.append(
                _mismatch(
                    "group_identity_changed",
                    f"第 {i} 级（{_role_cn(role)}）{a.path} 的组身份对不上："
                    f"(dev={a.identity.dev}, ino={a.identity.ino}) -> "
                    f"(dev={b.identity.dev}, ino={b.identity.ino})。{hint}",
                    level_path=a.path,
                    expected={"path": a.path, "dev": a.identity.dev, "ino": a.identity.ino},
                    actual={"path": b.path, "dev": b.identity.dev, "ino": b.identity.ino},
                )
            )

        if a.quota.signature != b.quota.signature:
            mismatches.append(
                _mismatch(
                    "quota_changed",
                    f"第 {i} 级（{_role_cn(role)}）{a.path} 的配额对不上："
                    f"cpu.max {a.quota.raw!r} -> {b.quota.raw!r}；"
                    "两次采样之间该级配额被修改（或看到的不是同一组）。",
                    level_path=a.path,
                    expected=a.quota.raw,
                    actual=b.quota.raw,
                )
            )

    # ---- 5. 组装逐级差值与限流定位 ----------------------------------------
    level_views: list[LevelView] = []
    for i in range(max(len(l1), len(l2))):
        a = l1[i] if i < len(l1) else None
        b = l2[i] if i < len(l2) else None
        ref = b or a
        assert ref is not None
        role = _role_for(i, max(len(l1), len(l2)))

        first_counters = a.stat.snapshot() if a is not None else {}
        second_counters = b.stat.snapshot() if b is not None else {}
        delta = _delta(first_counters, second_counters)

        # 同一 cgroup 生命周期内计数单调；若出现回退说明采样/身份异常。
        for key in ("nr_throttled", "nr_periods", "throttled_usec", "usage_usec"):
            dv = getattr(delta, key)
            if dv is not None and dv < 0:
                mismatches.append(
                    _mismatch(
                        "counter_regression",
                        f"第 {i} 级 {ref.path} 的 {key} 差值为负（{dv}），"
                        "计数器发生回退，通常意味着组被重建或采样异常，结果不可信，请重测。",
                        level_path=ref.path,
                        expected=first_counters.get(key),
                        actual=second_counters.get(key),
                    )
                )

        throttle_delta = delta.nr_throttled
        periods_delta = delta.nr_periods
        ratio = None
        if throttle_delta is not None and periods_delta and periods_delta > 0:
            ratio = round(throttle_delta / periods_delta, 4)
        throttled = bool(throttle_delta and throttle_delta > 0)

        level_views.append(
            LevelView(
                depth=i,
                role=role,
                path=ref.path,
                dev=ref.identity.dev if ref.identity else None,
                ino=ref.identity.ino if ref.identity else None,
                identity_available=ref.identity is not None,
                quota=quota_view(ref.quota),
                counters_first=first_counters,
                counters_second=second_counters,
                delta=delta,
                throttle_count=throttle_delta,
                throttled_period_ratio=ratio,
                throttled_in_window=throttled,
                accounting_note=_accounting_note(role),
                sample_error=(a.error if a is not None else None) or (b.error if b is not None else None),
            )
        )

    # ---- 结论 -------------------------------------------------------------
    if mismatches:
        codes = sorted({m.code for m in mismatches})
        summary = (
            "两次采样的身份/配额一致性校验未通过（"
            + "、".join(codes)
            + "），本次差值不能用于定位限流，请按提示重测。"
        )
        advice = (
            "请立即重新发起一个诊断会话（POST /api/diagnostics）进行**重测**；"
            "采样窗口内请避免：重启/重建目标容器或 cgroup（尤其同名组重建）、"
            "迁移进程所属组、修改任意一级的 cpu.max 配额。若故障本身伴随容器频繁重建，"
            "请在容器稳定运行后再采样，或直接在重建后的新组上发起新会话。"
        )
        return DiagnosisReport(
            status="retest_required",
            retest_required=True,
            requested_interval_seconds=requested_interval,
            elapsed_seconds=round(elapsed, 3),
            mismatches=mismatches,
            levels=level_views,
            throttled_levels=[],
            primary_level=None,
            summary=summary,
            advice=advice,
            counting_note=COUNTING_NOTE,
        )

    throttled_levels = [lv.path for lv in level_views if lv.throttled_in_window]
    primary = max(
        (lv for lv in level_views if lv.throttled_in_window),
        key=lambda lv: lv.throttle_count or 0,
        default=None,
    )

    proc_desc = f"{p1.comm!r}(宿主 PID {first.pid})"
    if primary is None:
        summary = (
            f"采样窗口约 {elapsed:.1f}s 内，进程 {proc_desc} 所在 cgroup 链共 "
            f"{len(level_views)} 级，各级 nr_throttled 均无新增，未观察到 CPU 限流。"
        )
        advice = (
            "若容器仍响应变慢，限流可能不是当前窗口的原因：可延长采样间隔、在业务高峰期复测，"
            "或排查 CPU 争用（cpuset/负载）、IO、锁等待与内存压力；也可查看各级 "
            "usage_usec/nr_periods 判断配额使用率。"
        )
    else:
        parts = []
        for lv in level_views:
            if lv.throttled_in_window:
                quota_desc = (
                    f"配额 {lv.quota.raw}（约 {lv.quota.effective_cpus} 核）"
                    if lv.quota.available and not lv.quota.unlimited
                    else "无显式配额(max)"
                )
                parts.append(
                    f"{lv.path}[{_role_cn(lv.role)}] 新增限流 {lv.throttle_count} 个周期"
                    f"（限流时长 +{lv.delta.throttled_usec or 0}us，{quota_desc}）"
                )
        summary = (
            f"采样窗口约 {elapsed:.1f}s 内，进程 {proc_desc} 的 cgroup 链上有 "
            f"{len(throttled_levels)} 级出现 CPU 限流：" + "；".join(parts) + "。"
            f" 最主要限流级别为 {primary.path}（{_role_cn(primary.role)}）。"
        )
        leaf = level_views[0] if level_views else None
        if leaf is not None and not leaf.throttled_in_window and primary.depth > 0:
            summary += (
                f" 进程直接所在组 {leaf.path} 自身新增限流为 0，"
                f"说明限流由祖先组 {primary.path} 的配额触发；祖先计数为整组口径，"
                "覆盖其下所有子组与进程（包括本目标进程之外的负载）。"
            )
        advice = (
            f"处置建议：检查 {primary.path} 这一级的 cpu.max（Docker/K8s 中对应"
            "容器或上层 slice/pod 的 CPU limit），按业务容量放宽配额或消除同组内"
            "争抢负载；调整后请用新会话复测确认 nr_throttled 不再增长。"
            "注意：若限流发生在祖先组，仅调整目标容器自身的 limit 可能无效。"
        )

    return DiagnosisReport(
        status="ok",
        retest_required=False,
        requested_interval_seconds=requested_interval,
        elapsed_seconds=round(elapsed, 3),
        mismatches=[],
        levels=level_views,
        throttled_levels=throttled_levels,
        primary_level=primary.path if primary else None,
        summary=summary,
        advice=advice,
        counting_note=COUNTING_NOTE,
    )


def report_second_sample_failed(
    first: Sample, requested_interval: float, error: str
) -> DiagnosisReport:
    """第 2 次采样无法完成（典型：PID 在窗口内消失）时的重测报告。"""
    elapsed = None  # 由调用方无法拿到 second monotonic；保持 None
    mismatch = _mismatch(
        "second_sample_failed",
        f"第 2 次采样失败：{error}。目标进程或其 cgroup 在采样窗口内消失/不可读，"
        "无法完成两次比对，请在目标稳定后重新发起诊断。",
    )
    level_views: list[LevelView] = []
    for i, level in enumerate(first.levels):
        role = _role_for(i, len(first.levels))
        level_views.append(
            LevelView(
                depth=i,
                role=role,
                path=level.path,
                dev=level.identity.dev if level.identity else None,
                ino=level.identity.ino if level.identity else None,
                identity_available=level.identity is not None,
                quota=quota_view(level.quota),
                counters_first=level.stat.snapshot(),
                counters_second={},
                delta=CounterDelta(),
                throttle_count=None,
                throttled_period_ratio=None,
                throttled_in_window=False,
                accounting_note=_accounting_note(role),
                sample_error=level.error,
            )
        )
    return DiagnosisReport(
        status="retest_required",
        retest_required=True,
        requested_interval_seconds=requested_interval,
        elapsed_seconds=elapsed,
        mismatches=[mismatch],
        levels=level_views,
        throttled_levels=[],
        primary_level=None,
        summary="第 2 次采样未能取得，一致性校验无法完成，请重测。",
        advice="请确认目标宿主 PID 在整个采样窗口内保持存活且 cgroup 未被重建，"
                "然后重新发起诊断会话重测。",
        counting_note=COUNTING_NOTE,
    )

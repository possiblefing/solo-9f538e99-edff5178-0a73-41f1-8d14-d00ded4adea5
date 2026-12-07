"""API 请求/响应模型（OpenAPI 文档即由这些模型生成）。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class DiagnosisRequest(BaseModel):
    pid: int = Field(
        ...,
        gt=0,
        description="要诊断的**宿主 PID**（在 /docs 所在部署中即宿主机 PID；"
        "Compose 已挂载宿主 /proc）。可用 `ps -ef` 或 `cat /proc/<pid>/cgroup` 确认。",
        examples=[12345],
    )
    interval_seconds: float = Field(
        5.0,
        gt=0,
        description="两次采样之间的间隔秒数。第 1 次采样在创建会话时立即完成，"
        "等待该间隔后自动进行第 2 次采样并计算新增计数。建议 5~15 秒；"
        "实际允许范围由服务端 SAMPLE_MIN_INTERVAL/SAMPLE_MAX_INTERVAL 限定。",
        examples=[8.0],
    )
    note: str | None = Field(
        None,
        max_length=500,
        description="可选备注（如故障现象、容器名），仅用于会话记录。",
    )


class QuotaView(BaseModel):
    raw: str = Field(description="cpu.max 原始内容，例如 '100000 100000' 或 'max 100000'")
    available: bool = Field(description="cpu.max 是否存在且可解析")
    unlimited: bool = Field(description="是否为 max（无 CPU 配额）")
    quota_us: int | None = Field(description="周期内配额微秒数；max 时为 null")
    period_us: int = Field(description="调度周期微秒数（通常 100000）")
    effective_cpus: float | None = Field(description="折算的 CPU 核数 = quota/period；无限额为 null")


class CounterDelta(BaseModel):
    usage_usec: int | None = None
    user_usec: int | None = None
    system_usec: int | None = None
    nr_periods: int | None = Field(None, description="窗口内新增统计周期数")
    nr_throttled: int | None = Field(
        None, description="窗口内**新增限流次数**（nr_throttled 差值，单位：被限流的周期数）"
    )
    throttled_usec: int | None = Field(None, description="窗口内新增被限流时长（微秒）")
    nr_bursts: int | None = None
    burst_usec: int | None = None


class LevelView(BaseModel):
    depth: int = Field(description="距进程所在组的层数：0=进程直接所属组，1=父组，依此类推")
    role: Literal["process_group", "ancestor", "root"]
    path: str = Field(description="内核 cgroup 路径（相对 cgroup v2 根）")
    dev: int | None = Field(description="cgroup 目录所在设备号（组身份之一）")
    ino: int | None = Field(description="cgroup 目录 inode（组身份之一；同名重建后会变）")
    identity_available: bool
    quota: QuotaView
    counters_first: dict[str, int] = Field(description="第 1 次采样的 cpu.stat 计数")
    counters_second: dict[str, int] = Field(description="第 2 次采样的 cpu.stat 计数")
    delta: CounterDelta
    throttle_count: int | None = Field(description="新增限流次数，等同 delta.nr_throttled")
    throttled_period_ratio: float | None = Field(
        None, description="新增限流周期 / 新增 nr_periods"
    )
    throttled_in_window: bool = Field(description="窗口内该级是否出现新增限流（>0）")
    count_scope: Literal["cgroup_whole_group"] = Field(
        "cgroup_whole_group",
        description="计数口径：内核按整个 cgroup 递归统计，包含本组全部进程与子组。",
    )
    accounting_note: str = Field(description="该级计数口径的中文说明")
    sample_error: str | None = None


class MismatchView(BaseModel):
    code: str = Field(
        description="不一致类型：process_identity_changed / process_gone / "
        "group_path_changed / group_identity_changed / quota_changed / "
        "hierarchy_depth_changed / counter_regression / second_sample_failed"
    )
    level_path: str | None = None
    message: str
    expected: Any = None
    actual: Any = None


class ProcessView(BaseModel):
    pid: int
    starttime_ticks: int = Field(description="/proc/<pid>/stat 第 22 字段，进程实例身份")
    comm: str
    exe: str | None = None
    cmdline: str | None = None


class LevelSnapshotView(BaseModel):
    path: str
    dev: int | None
    ino: int | None
    quota: QuotaView
    counters: dict[str, int]
    counters_local: dict[str, int] | None = Field(
        None, description="cpu.stat.local（若内核提供）的非递归本地计数"
    )
    error: str | None = None


class SampleView(BaseModel):
    captured_at: str
    monotonic: float
    pid: int
    process: ProcessView
    cgroup_path: str
    levels: list[LevelSnapshotView]


class DiagnosisReport(BaseModel):
    status: Literal["ok", "retest_required"]
    retest_required: bool
    requested_interval_seconds: float
    elapsed_seconds: float | None = Field(None, description="两次采样实际间隔")
    mismatches: list[MismatchView]
    levels: list[LevelView]
    throttled_levels: list[str] = Field(
        description="窗口内出现新增限流的各级路径（叶子在前）"
    )
    primary_level: str | None = Field(None, description="新增限流次数最多的一级路径")
    summary: str
    advice: str
    counting_note: str


class SessionView(BaseModel):
    session_id: str
    status: Literal[
        "waiting_second_sample",
        "completed",
        "retest_required",
        "failed",
        "cancelled",
    ]
    pid: int
    note: str | None = None
    interval_seconds: float
    created_at: str
    sample1: SampleView | None = None
    sample2: SampleView | None = None
    report: DiagnosisReport | None = None
    error: str | None = None
    round_id: str | None = Field(
        None, description="第二次采样所在的调度轮次 ID（对应 GET /api/rounds）"
    )
    next_poll_hint: str = Field(
        "请轮询 GET /api/diagnostics/{session_id}，直到 status 变为 completed/retest_required"
    )


class SessionListItem(BaseModel):
    session_id: str
    status: str
    pid: int
    interval_seconds: float
    created_at: str
    retest_required: bool = False
    primary_level: str | None = None


class RoundView(BaseModel):
    """一轮第二次采样的执行记录：同轮合并的观测证据。"""

    round_id: str
    started_at: str
    member_session_ids: list[str] = Field(description="组轮时的全部成员会话")
    skipped_session_ids: list[str] = Field(
        description="轮次执行前已取消/结束的会话（保持取消，不影响其余成员）"
    )
    shared_level_paths: list[str] = Field(
        description="被 >=2 个会话引用、本轮只读一次的共同祖先级路径"
    )
    cpu_stat_reads: int = Field(
        description="本轮 cpu.stat 实际读取次数（共享祖先只计 1 次）"
    )
    cpu_stat_local_reads: int = 0
    cpu_max_reads: int = 0
    identity_reads: int = 0
    duration_seconds: float = Field(description="本轮执行到全部报告生成的用时（秒）")
    outcomes: dict[str, str] = Field(description="各成员会话的最终状态")


class HealthView(BaseModel):
    status: str
    service: str
    cgroup_root: str
    proc_root: str
    cgroup_v2_root_detected: bool
    cgroup2_magic: bool | None = None
    cgroup_controllers: str | None = None

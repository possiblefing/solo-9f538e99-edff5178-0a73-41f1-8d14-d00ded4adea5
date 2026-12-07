"""第二次采样的**同轮合并**调度器。

背景：值班员同时查多个容器的 CPU 限流时，若每个会话各自做第二次采样，
处于同一条祖先链上的会话会反复读同一个祖先组的 ``cpu.stat``（例如根组
与上层 slice 会被每个会话各读一遍）。

本调度器把“到点相近”的会话合进**同一轮**：

* 每个会话从**首采完成**起算，等满自己的采样间隔才到点
  （``due = sample1.monotonic + interval``）；
* 最早到点的会话到点时，所有已登记且 ``due <= 最早到点 + 额外等待上限``
  的会话合为一轮；额外等待上限由 ``SAMPLE_BATCH_MAX_EXTRA_WAIT`` 配置，
  任何会话的额外等待都不超过该值；若到点时没有其他会话可凑轮，则立即
  执行，**不**空等；
* 一轮的执行时刻 = 轮内最晚到点时刻（``max(due)``）——共同祖先的
  ``cpu.stat`` 须等使用这份读数的会话**全都到点后**才读，且全轮只读一次；
* 每个会话仍然各自读 ``/proc/<pid>/{stat,cgroup}`` 核对进程身份与组路径，
  并用自己的首采计算限流增量与实际间隔；共享的只是共同祖先级的单次
  读取结果（同一时刻、同一内核计数，对所有会话等价）；
* 已取消的会话保持取消，同轮其余诊断继续执行。
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from . import cgroup as cg
from .config import Settings
from .engine import evaluate, report_second_sample_failed
from .procfs import (
    CgroupV2PathMissingError,
    ProcessIdentity,
    ProcessNotFoundError,
)
from .sampler import build_sample, read_process_and_chain

if TYPE_CHECKING:  # 避免与 sessions.py 循环导入
    from .sessions import Session

logger = logging.getLogger("cgroup_doctor")


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


@dataclass
class RoundRecord:
    """一轮第二次采样的执行记录（用于观测合并效果与自测断言）。"""

    round_id: str
    started_at: str
    member_session_ids: list[str]  # 组轮时的全部成员
    skipped_session_ids: list[str]  # 执行前已取消/非等待状态的成员
    shared_level_paths: list[str]  # 被 >=2 个会话引用、只读一次的共同祖先级
    cpu_stat_reads: int  # 本轮 cpu.stat 实际读取次数
    cpu_stat_local_reads: int
    cpu_max_reads: int
    identity_reads: int
    duration_seconds: float  # 从轮次开始执行到全部报告生成完毕的用时
    outcomes: dict[str, str] = field(default_factory=dict)  # session_id -> 最终状态


class RoundScheduler:
    """把到点相近的会话合并成一轮执行第二次采样。"""

    def __init__(self, settings: Settings, max_round_records: int = 64) -> None:
        self.settings = settings
        self._pending: dict[str, Session] = {}
        self._changed = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._rounds: deque[RoundRecord] = deque(maxlen=max_round_records)

    # ------------------------------------------------------------------ #
    # 登记 / 注销
    # ------------------------------------------------------------------ #
    def register(self, session: "Session") -> None:
        """登记一个等待第二次采样的会话（需在事件循环内调用）。"""
        self._pending[session.session_id] = session
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())
        self._changed.set()
        logger.info(
            "session %s scheduled due in %.3fs (pending=%d)",
            session.session_id,
            session.due_monotonic - time.monotonic(),
            len(self._pending),
        )

    def unregister(self, session_id: str) -> None:
        """注销会话（取消时调用）；若它尚未执行，将其移出待执行集合。"""
        if self._pending.pop(session_id, None) is not None:
            self._changed.set()

    def list_rounds(self) -> list[RoundRecord]:
        """最近的轮次记录，新的在前。"""
        return list(reversed(self._rounds))

    # ------------------------------------------------------------------ #
    # 调度主循环
    # ------------------------------------------------------------------ #
    async def _loop(self) -> None:
        while True:
            if not self._pending:
                await self._wait_change()
                continue
            now = time.monotonic()
            earliest = min(s.due_monotonic for s in self._pending.values())
            if now < earliest:
                await self._sleep_until(earliest)
                continue
            # 最早到点的会话到点：把额外等待不超过上限的会话合为一轮。
            horizon = earliest + self.settings.batch_max_extra_wait_seconds
            members = [s for s in self._pending.values() if s.due_monotonic <= horizon]
            if len(members) > 1:
                # 共同祖先的读数须等轮内所有会话都到点后再取。
                t_round = max(s.due_monotonic for s in members)
            else:
                # 没有可凑轮的会话：立即执行，不空等额外等待上限。
                t_round = now
            if now < t_round:
                await self._sleep_until(t_round)
                continue  # 醒来后重新评估（期间可能有新会话登记加入本轮）
            for s in members:
                self._pending.pop(s.session_id, None)
            await self._execute_round(members)

    async def _wait_change(self) -> None:
        self._changed.clear()
        await self._changed.wait()
        self._changed.clear()

    async def _sleep_until(self, deadline: float) -> None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        self._changed.clear()
        try:
            await asyncio.wait_for(self._changed.wait(), remaining)
        except asyncio.TimeoutError:
            pass
        finally:
            self._changed.clear()

    # ------------------------------------------------------------------ #
    # 轮次执行
    # ------------------------------------------------------------------ #
    async def _execute_round(self, members: list["Session"]) -> None:
        round_id = uuid.uuid4().hex[:8]
        started = time.monotonic()
        stats = cg.ReadStats()
        active = [s for s in members if s.status == "waiting_second_sample"]
        skipped = [s for s in members if s.status != "waiting_second_sample"]
        for s in active:
            s.round_id = round_id
        if skipped:
            logger.info(
                "round %s skips %d cancelled/finished session(s): %s",
                round_id,
                len(skipped),
                [s.session_id for s in skipped],
            )
        if not active:
            return

        shared_paths: list[str] = []
        outcomes: dict[str, str] = {}
        try:
            # 1) 每个会话各自读进程身份与 cgroup 链（/proc 是会话私有核对项）。
            proc_results = await asyncio.gather(
                *(
                    asyncio.to_thread(read_process_and_chain, self.settings, s.pid)
                    for s in active
                ),
                return_exceptions=True,
            )
            live: list[tuple[Session, ProcessIdentity, str, list[str]]] = []
            for s, res in zip(active, proc_results):
                if s.status != "waiting_second_sample":
                    continue  # 执行期间被取消：保持取消
                if isinstance(res, (ProcessNotFoundError, CgroupV2PathMissingError)):
                    logger.warning(
                        "round %s session %s second sample failed: %s",
                        round_id, s.session_id, res,
                    )
                    s.report = report_second_sample_failed(s.sample1, s.interval, str(res))
                    s.status = "retest_required"
                    continue
                if isinstance(res, BaseException):
                    logger.error("round %s session %s proc read error: %s",
                                 round_id, s.session_id, res)
                    s.status = "failed"
                    s.error = f"{type(res).__name__}: {res}"
                    continue
                process, cgroup_path, chain = res
                live.append((s, process, cgroup_path, chain))

            # 2) 统计链上各级被引用次数：>=2 的是本轮共同祖先，只读一次。
            counts: Counter[str] = Counter()
            for _, _, _, chain in live:
                counts.update(chain)
            shared_paths = sorted(p for p, c in counts.items() if c >= 2)

            # 3) 共同祖先级全轮只读一次（此时轮内会话均已到点）。
            shared_levels: dict[str, cg.LevelSample] = {}
            if shared_paths:
                shared_results = await asyncio.gather(
                    *(
                        asyncio.to_thread(cg.sample_level, self.settings.cgroup_root, p, stats)
                        for p in shared_paths
                    )
                )
                shared_levels = dict(zip(shared_paths, shared_results))

            # 4) 各会话的私有级（只被自己引用）各自读取。
            private_keys: list[tuple[int, str]] = []
            for idx, (_, _, _, chain) in enumerate(live):
                for path in chain:
                    if path not in shared_levels:
                        private_keys.append((idx, path))
            private_results = await asyncio.gather(
                *(
                    asyncio.to_thread(cg.sample_level, self.settings.cgroup_root, p, stats)
                    for _, p in private_keys
                )
            )
            private_levels: dict[tuple[int, str], cg.LevelSample] = dict(
                zip(private_keys, private_results)
            )

            # 5) 组装各会话样本 2 并分别比对：进程身份、组路径、各级身份与配额
            #    都按会话各自核对；限流增量与实际间隔按各自首采计算。
            sample_monotonic = time.monotonic()
            for idx, (s, process, cgroup_path, chain) in enumerate(live):
                if s.status != "waiting_second_sample":
                    continue  # 执行期间被取消：保持取消
                levels_by_path = dict(shared_levels)
                for path in chain:
                    key = (idx, path)
                    if key in private_levels:
                        levels_by_path[path] = private_levels[key]
                sample2 = build_sample(
                    pid=s.pid,
                    process=process,
                    cgroup_path=cgroup_path,
                    chain=chain,
                    levels_by_path=levels_by_path,
                    monotonic=sample_monotonic,
                )
                s.sample2 = sample2
                report = evaluate(s.sample1, sample2, s.interval)
                s.report = report
                s.status = "retest_required" if report.retest_required else "completed"
        except Exception as exc:  # noqa: BLE001 - 任何意外都落到会话状态而非拖垮调度器
            logger.exception("round %s crashed", round_id)
            for s in active:
                if s.status == "waiting_second_sample":
                    s.status = "failed"
                    s.error = f"{type(exc).__name__}: {exc}"
        finally:
            duration = time.monotonic() - started
            for s in active:
                outcomes[s.session_id] = s.status
            record = RoundRecord(
                round_id=round_id,
                started_at=_now_iso(),
                member_session_ids=[s.session_id for s in members],
                skipped_session_ids=[s.session_id for s in skipped],
                shared_level_paths=shared_paths,
                cpu_stat_reads=stats.cpu_stat_reads,
                cpu_stat_local_reads=stats.cpu_stat_local_reads,
                cpu_max_reads=stats.cpu_max_reads,
                identity_reads=stats.identity_reads,
                duration_seconds=round(duration, 4),
                outcomes=outcomes,
            )
            self._rounds.append(record)
            logger.info(
                "round %s done: members=%d shared_levels=%s cpu_stat_reads=%d "
                "duration=%.3fs outcomes=%s",
                round_id,
                len(members),
                shared_paths,
                stats.cpu_stat_reads,
                duration,
                outcomes,
            )

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

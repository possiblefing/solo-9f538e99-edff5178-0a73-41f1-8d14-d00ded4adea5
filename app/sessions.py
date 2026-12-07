"""诊断会话管理：每个会话独立完成“采样 1 -> 等待间隔 -> 采样 2 -> 比对”。

会话之间互不阻塞：第二次采样由独立 asyncio 任务驱动，文件读取放到
线程池（``asyncio.to_thread``），因此等待某个会话的第二次采样期间，
事件循环仍可立即接受并发起其他诊断。
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .config import Settings
from .engine import evaluate, report_second_sample_failed, sample_to_view
from .procfs import CgroupV2PathMissingError, ProcessNotFoundError
from .sampler import Sample, take_sample
from .schemas import DiagnosisReport, SessionView

logger = logging.getLogger("cgroup_doctor")

WAITING = "waiting_second_sample"
COMPLETED = "completed"
RETEST = "retest_required"
FAILED = "failed"
CANCELLED = "cancelled"

TERMINAL_STATUSES = {COMPLETED, RETEST, FAILED, CANCELLED}


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


@dataclass
class Session:
    pid: int
    interval: float
    created_at: str
    note: str | None
    sample1: Sample
    session_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    sample2: Sample | None = None
    report: DiagnosisReport | None = None
    status: str = WAITING
    error: str | None = None
    task: asyncio.Task | None = None
    created_monotonic: float = field(default_factory=time.monotonic)

    def to_view(self) -> SessionView:
        return SessionView(
            session_id=self.session_id,
            status=self.status,  # type: ignore[arg-type]
            pid=self.pid,
            note=self.note,
            interval_seconds=self.interval,
            created_at=self.created_at,
            sample1=sample_to_view(self.sample1) if self.sample1 else None,
            sample2=sample_to_view(self.sample2) if self.sample2 else None,
            report=self.report,
            error=self.error,
        )


class SessionManager:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._sessions: dict[str, Session] = {}
        self._tasks: set[asyncio.Task] = set()

    def _prune_locked(self) -> None:
        """删除超过 TTL 的已结束会话，避免内存无限增长。"""
        now = time.monotonic()
        ttl = self.settings.session_ttl_seconds
        expired = [
            sid
            for sid, sess in self._sessions.items()
            if sess.status in TERMINAL_STATUSES
            and sess.task is not None
            and sess.task.done()
            and now - sess.created_monotonic > ttl
        ]
        for sid in expired:
            self._sessions.pop(sid, None)

    async def create(self, pid: int, interval: float, note: str | None = None) -> Session:
        self._prune_locked()
        if len(self._sessions) >= self.settings.max_sessions:
            raise RuntimeError(
                f"会话数已达上限 {self.settings.max_sessions}，请等待旧会话过期或取消后再发起"
            )

        # 第 1 次采样在请求内同步完成：调用方拿到响应时样本 1 已落定，
        # 也保证后续演示脚本可以精确地在“样本 1 之后”执行重建。
        sample1 = await asyncio.to_thread(take_sample, self.settings, pid)

        session = Session(
            pid=pid,
            interval=interval,
            created_at=_now_iso(),
            note=note,
            sample1=sample1,
        )
        self._sessions[session.session_id] = session
        task = asyncio.create_task(self._run_second_sample(session))
        session.task = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        logger.info(
            "session %s created pid=%s interval=%.1fs chain=%s",
            session.session_id,
            pid,
            interval,
            [lv.path for lv in sample1.levels],
        )
        return session

    async def _run_second_sample(self, session: Session) -> None:
        try:
            await asyncio.sleep(session.interval)
            try:
                sample2 = await asyncio.to_thread(take_sample, self.settings, session.pid)
            except (ProcessNotFoundError, CgroupV2PathMissingError) as exc:
                logger.warning("session %s second sample failed: %s", session.session_id, exc)
                session.status = RETEST
                session.report = report_second_sample_failed(
                    session.sample1, session.interval, str(exc)
                )
                return

            session.sample2 = sample2
            report = evaluate(session.sample1, sample2, session.interval)
            session.report = report
            session.status = RETEST if report.retest_required else COMPLETED
            logger.info(
                "session %s finished status=%s primary=%s",
                session.session_id,
                session.status,
                report.primary_level,
            )
        except asyncio.CancelledError:
            session.status = CANCELLED
            logger.info("session %s cancelled", session.session_id)
            raise
        except Exception as exc:  # noqa: BLE001 - 任何意外都要落到会话状态而非拖垮进程
            logger.exception("session %s crashed", session.session_id)
            session.status = FAILED
            session.error = f"{type(exc).__name__}: {exc}"

    def get(self, session_id: str) -> Session | None:
        return self._sessions.get(session_id)

    def list_sessions(self) -> list[Session]:
        self._prune_locked()
        return sorted(self._sessions.values(), key=lambda s: s.created_at, reverse=True)

    async def cancel(self, session_id: str) -> Session | None:
        session = self._sessions.get(session_id)
        if session is None:
            return None
        if session.status == WAITING:
            session.status = CANCELLED  # 立即反映取消请求，任务的 CancelledError 处理会保持该状态
            session.error = "用户取消"
            if session.task is not None:
                session.task.cancel()
        return session

    async def aclose(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

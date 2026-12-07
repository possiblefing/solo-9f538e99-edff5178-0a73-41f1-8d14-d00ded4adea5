"""诊断会话管理：采样 1 -> 登记到点时刻 -> 调度器同轮合并采样 2 -> 比对。

会话之间互不阻塞：第二次采样由 :class:`app.scheduler.RoundScheduler` 统一
驱动——到点相近的会话合在一轮，共同祖先的 ``cpu.stat`` 只读一次；文件
读取放到线程池（``asyncio.to_thread``），等待期间事件循环仍可立即接受
并发起其他诊断。
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .config import Settings
from .engine import sample_to_view
from .sampler import Sample, take_sample
from .scheduler import RoundScheduler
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
    created_monotonic: float = field(default_factory=time.monotonic)
    # 到点时刻：首采完成 + 自己的采样间隔（调度器据此组轮）。
    due_monotonic: float = 0.0
    round_id: str | None = None

    def __post_init__(self) -> None:
        if self.due_monotonic == 0.0:
            self.due_monotonic = self.sample1.monotonic + self.interval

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
            round_id=self.round_id,
        )


class SessionManager:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._sessions: dict[str, Session] = {}
        self.scheduler = RoundScheduler(settings)

    def _prune_locked(self) -> None:
        """删除超过 TTL 的已结束会话，避免内存无限增长。"""
        now = time.monotonic()
        ttl = self.settings.session_ttl_seconds
        expired = [
            sid
            for sid, sess in self._sessions.items()
            if sess.status in TERMINAL_STATUSES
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
        # 登记到调度器：从首采完成起算等满 interval 到点，与到点相近的
        # 其他会话合在一轮做第二次采样。
        self.scheduler.register(session)
        logger.info(
            "session %s created pid=%s interval=%.1fs chain=%s",
            session.session_id,
            pid,
            interval,
            [lv.path for lv in sample1.levels],
        )
        return session

    def get(self, session_id: str) -> Session | None:
        return self._sessions.get(session_id)

    def list_sessions(self) -> list[Session]:
        self._prune_locked()
        return sorted(self._sessions.values(), key=lambda s: s.created_at, reverse=True)

    def list_rounds(self):
        """最近的第二次采样轮次记录（新的在前），供 /api/rounds 输出。"""
        return self.scheduler.list_rounds()

    async def cancel(self, session_id: str) -> Session | None:
        session = self._sessions.get(session_id)
        if session is None:
            return None
        if session.status == WAITING:
            session.status = CANCELLED  # 已取消的会话保持取消，同轮其余诊断继续
            session.error = "用户取消"
            self.scheduler.unregister(session_id)
        return session

    async def aclose(self) -> None:
        await self.scheduler.aclose()

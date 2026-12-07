"""cgroup-doctor：Linux cgroup v2 CPU 限流逐级诊断服务。

启动：``uvicorn app.main:app --host 0.0.0.0 --port 8000``
文档：``/docs``（Swagger UI），在 ``POST /api/diagnostics`` 中按宿主 PID
与采样间隔发起实测，再轮询会话结果。
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse

from . import cgroup as cg
from .config import Settings, load_settings
from .engine import sample_to_view
from .procfs import CgroupV2PathMissingError, ProcessNotFoundError
from .sampler import take_sample
from .schemas import (
    DiagnosisRequest,
    HealthView,
    RoundView,
    SessionListItem,
    SessionView,
)
from .sessions import SessionManager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("cgroup_doctor")

API_DESCRIPTION = """
## cgroup v2 CPU 限流逐级诊断

值班场景：容器响应变慢时，按**宿主 PID** 找到进程所在的 cgroup v2 组，
沿层级向上逐级读取内核提供的 **`cpu.max` 配额** 与 **`cpu.stat.nr_throttled`
新增限流次数**，定位限流发生在哪一级。

### 使用流程（可直接在 /docs 操作）

1. 在宿主机上确认目标进程的宿主 PID（`ps -ef`，或 `cat /proc/<pid>/cgroup`
   看到 `0::/...` 路径）。
2. 调用 `POST /api/diagnostics`，填入 `pid` 与 `interval_seconds`（建议 5~15）。
   - 服务端立即完成**第 1 次采样**并返回 `session_id`；
   - 后台等待间隔后自动完成**第 2 次采样**并比对。
3. 轮询 `GET /api/diagnostics/{session_id}`：
   - `waiting_second_sample`：第二次采样进行中，**此时可随时发起其他诊断**；
   - `completed`：两次身份/配额一致，`report` 给出逐级差值与限流级别；
   - `retest_required`：两次采样在进程身份、所属组或任一级组的身份
     （cgroup 目录 inode）/配额上对不上，请按 `report.mismatches` 提示重测。

### 同轮合并（同时诊断多个容器时）

同时发起多个诊断时，各会话从**首采完成**起算等满自己的间隔才到点；
到点相近（差距不超过 `SAMPLE_BATCH_MAX_EXTRA_WAIT`，默认 2s）的会话会合在
**同一轮**做第二次采样：轮内共同祖先的 `cpu.stat` **只读一次**（须等使用
这份读数的会话全都到点后才读），每个会话仍各自核对进程身份、组路径、
各级组身份与配额，并按自己的首采计算限流增量与实际间隔。已取消的会话
保持取消，不影响同轮其余诊断。`GET /api/rounds` 可查看每轮的成员、
共享级与 `cpu.stat` 实际读取次数。

### 口径说明

- 每一级的 `throttle_count` 是窗口内 `nr_throttled` 的差值（被限流的周期数）。
- cgroup v2 的 `cpu.stat` 按**整组递归**统计：祖先组计数包含其下所有子组与
  全部进程，不只目标 PID；报告中每一级都带 `count_scope=cgroup_whole_group`
  与中文说明。
- 组身份使用 cgroup 目录的 `(st_dev, st_ino)`：**同名组删除重建后路径不变、
  inode 改变**，会被一致性校验捕获。

### Docker Compose

```bash
docker compose up --build -d cgroup-doctor
# 样例演示（仅祖先组限流 + 同名组重建 + 多容器同轮合并）：
docker compose --profile demo run --rm demo-lab
```
"""


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()

    manager = SessionManager(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # 关闭时取消所有仍在等待第二次采样的会话任务。
        yield
        await manager.aclose()

    app = FastAPI(
        title="cgroup-doctor · cgroup v2 CPU 限流诊断",
        version="1.0.0",
        description=API_DESCRIPTION,
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        lifespan=lifespan,
    )

    app.state.settings = settings
    app.state.sessions = manager

    @app.get("/", include_in_schema=False)
    async def root() -> RedirectResponse:
        return RedirectResponse(url="/docs")

    @app.get(
        "/healthz",
        response_model=HealthView,
        tags=["运维"],
        summary="健康检查与 cgroup v2 根探测",
    )
    async def healthz() -> HealthView:
        controllers = cg.read_text(f"{settings.cgroup_root}/cgroup.controllers")
        fs_type = cg.cgroup_fs_type(settings.cgroup_root)
        return HealthView(
            status="ok",
            service="cgroup-doctor",
            cgroup_root=settings.cgroup_root,
            proc_root=settings.proc_root,
            cgroup_v2_root_detected=cg.is_cgroup_v2_root(settings.cgroup_root),
            cgroup2_magic=(fs_type == "cgroup2") if fs_type is not None else None,
            cgroup_controllers=controllers,
        )

    @app.get(
        "/api/pids/{pid}/cgroup-tree",
        tags=["探测"],
        summary="单次预览：读取某宿主 PID 的 cgroup 链与当前配额/计数（不做双采样）",
    )
    async def inspect_pid(pid: int) -> dict:
        if pid <= 0:
            raise HTTPException(status_code=422, detail={"code": "invalid_pid", "message": "pid 必须为正整数"})
        try:
            sample = await asyncio.to_thread(take_sample, settings, pid)
        except ProcessNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "process_not_found", "message": str(exc)}) from exc
        except CgroupV2PathMissingError as exc:
            raise HTTPException(status_code=409, detail={"code": "cgroup_v2_missing", "message": str(exc)}) from exc
        return sample_to_view(sample).model_dump()

    @app.post(
        "/api/diagnostics",
        response_model=SessionView,
        status_code=201,
        tags=["诊断会话"],
        summary="发起双采样诊断：立即采样第 1 次，间隔后自动采样第 2 次并比对",
    )
    async def create_diagnosis(req: DiagnosisRequest) -> SessionView:
        try:
            settings.validate_interval(req.interval_seconds)
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "interval_out_of_range",
                    "message": str(exc),
                    "min": settings.min_interval,
                    "max": settings.max_interval,
                },
            ) from exc

        try:
            session = await manager.create(req.pid, req.interval_seconds, req.note)
        except ProcessNotFoundError as exc:
            raise HTTPException(
                status_code=404, detail={"code": "process_not_found", "message": str(exc)}
            ) from exc
        except CgroupV2PathMissingError as exc:
            raise HTTPException(
                status_code=409, detail={"code": "cgroup_v2_missing", "message": str(exc)}
            ) from exc
        except RuntimeError as exc:
            raise HTTPException(
                status_code=429, detail={"code": "too_many_sessions", "message": str(exc)}
            ) from exc
        return session.to_view()

    @app.get(
        "/api/diagnostics",
        response_model=list[SessionListItem],
        tags=["诊断会话"],
        summary="列出最近的诊断会话（新的在前）",
    )
    async def list_diagnostics() -> list[SessionListItem]:
        return [
            SessionListItem(
                session_id=s.session_id,
                status=s.status,
                pid=s.pid,
                interval_seconds=s.interval,
                created_at=s.created_at,
                retest_required=s.report.retest_required if s.report else False,
                primary_level=s.report.primary_level if s.report else None,
            )
            for s in manager.list_sessions()
        ]

    @app.get(
        "/api/diagnostics/{session_id}",
        response_model=SessionView,
        tags=["诊断会话"],
        summary="查询会话状态与报告（轮询此接口等待第二次采样）",
    )
    async def get_diagnosis(session_id: str) -> SessionView:
        session = manager.get(session_id)
        if session is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "session_not_found", "message": f"会话 {session_id} 不存在"},
            )
        return session.to_view()

    @app.get(
        "/api/rounds",
        response_model=list[RoundView],
        tags=["诊断会话"],
        summary="列出最近的第二次采样轮次（同轮合并的观测：成员、共享祖先、cpu.stat 实读次数）",
    )
    async def list_rounds() -> list[RoundView]:
        return [
            RoundView(
                round_id=r.round_id,
                started_at=r.started_at,
                member_session_ids=r.member_session_ids,
                skipped_session_ids=r.skipped_session_ids,
                shared_level_paths=r.shared_level_paths,
                cpu_stat_reads=r.cpu_stat_reads,
                cpu_stat_local_reads=r.cpu_stat_local_reads,
                cpu_max_reads=r.cpu_max_reads,
                identity_reads=r.identity_reads,
                duration_seconds=r.duration_seconds,
                outcomes=r.outcomes,
            )
            for r in manager.list_rounds()
        ]

    @app.post(
        "/api/diagnostics/{session_id}/cancel",
        response_model=SessionView,
        tags=["诊断会话"],
        summary="取消仍在等待第二次采样的会话",
    )
    async def cancel_diagnosis(session_id: str) -> SessionView:
        session = await manager.cancel(session_id)
        if session is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "session_not_found", "message": f"会话 {session_id} 不存在"},
            )
        return session.to_view()

    return app


# 供 `uvicorn app.main:app` 使用的默认应用（读取环境变量配置）。
app = create_app()

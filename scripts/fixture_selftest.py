#!/usr/bin/env python3
"""无 Docker / 无特权环境下的端到端自测脚本。

做法：

1. 在临时目录构造**模拟 cgroup v2 文件系统**（``cpu.max`` / ``cpu.stat`` /
   cgroup 目录 inode）与**模拟 /proc**（``<pid>/cgroup``、``<pid>/stat``）；
2. 以这些目录为 ``CGROUP_ROOT`` / ``PROC_ROOT`` 启动**真实的 uvicorn**
   （``app.main:app``）；
3. 用标准库 urllib 走真实 HTTP，复现 Docker 样例的两个场景：
   - 仅祖先组限流：后台“模拟内核”推进祖先 cpu.stat，叶子不推进限流；
   - 同名组重建：在会话两次采样之间把 app 目录改名后同名重建（inode 变化）；
4. 额外验证等待期间可并发发起其他诊断。

这验证的是应用全部逻辑与 HTTP 链路；cgroup 文件接口的真实性由
`tests/` 中的真实根组采样测试与 Docker demo-lab 在真实宿主 cgroup 上补充。

用法（先装好 fastapi/uvicorn）：
    python3 scripts/fixture_selftest.py [--port 8011]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------- #
# 模拟内核：周期性推进 cpu.stat（原子替换，模拟内核写入）
# --------------------------------------------------------------------------- #
class FakeKernel:
    def __init__(self, cgdir: Path, *, throttle: bool, start_nr_periods: int = 1000) -> None:
        self.cgdir = cgdir
        self.throttle = throttle
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.counters = {
            "usage_usec": 10_000_000,
            "user_usec": 8_000_000,
            "system_usec": 2_000_000,
            "nr_periods": start_nr_periods,
            "nr_throttled": 0,
            "throttled_usec": 0,
            "nr_bursts": 0,
            "burst_usec": 0,
        }
        self._write()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _write(self) -> None:
        lines = [f"{k} {v}" for k, v in self.counters.items()]
        tmp = self.cgdir / "cpu.stat.tmp"
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(tmp, self.cgdir / "cpu.stat")

    def _loop(self) -> None:
        while not self._stop.wait(0.1):
            with self._lock:
                # 每 100ms 一个周期；受限组几乎每个周期都被限流。
                self.counters["nr_periods"] += 1
                self.counters["usage_usec"] += 100_000
                self.counters["user_usec"] += 80_000
                self.counters["system_usec"] += 20_000
                if self.throttle:
                    self.counters["nr_throttled"] += 1
                    self.counters["throttled_usec"] += 90_000
            self._write()

    def stop(self) -> None:
        self._stop.set()
        self.thread.join(timeout=2)


def write_cpu_max(cgdir: Path, raw: str) -> None:
    cgdir.mkdir(parents=True, exist_ok=True)
    (cgdir / "cpu.max").write_text(raw + "\n", encoding="utf-8")


def write_fake_proc(proc_root: Path, pid: int, cg_path: str, starttime: int, comm: str) -> None:
    pdir = proc_root / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "cgroup").write_text(f"0::{cg_path}\n", encoding="utf-8")
    fields = ["R"] + ["0"] * 49  # /proc/<pid>/stat 字段 3..52
    fields[19] = str(starttime)  # 字段 22 starttime -> 下标 19
    (pdir / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields) + "\n", encoding="utf-8")
    (pdir / "cmdline").write_bytes(comm.encode() + b"\x00")
    try:
        (pdir / "exe").symlink_to("/bin/true")
    except FileExistsError:
        pass


# --------------------------------------------------------------------------- #
# HTTP  helpers
# --------------------------------------------------------------------------- #
def request(method: str, base: str, path: str, payload: dict | None = None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        base + path, data=data, method=method,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read().decode()
            return resp.status, json.loads(body) if body else None
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def wait_health(base: str, timeout: float = 40) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            status, body = request("GET", base, "/healthz")
            if status == 200:
                return body
        except OSError:
            pass
        time.sleep(0.3)
    raise RuntimeError("server not healthy")


def create(base: str, pid: int, interval: float, note: str) -> dict:
    status, body = request("POST", base, "/api/diagnostics",
                          {"pid": pid, "interval_seconds": interval, "note": note})
    assert status == 201, f"create failed {status}: {body}"
    return body


def wait_session(base: str, sid: str, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        _, body = request("GET", base, f"/api/diagnostics/{sid}")
        if body["status"] != "waiting_second_sample":
            return body
        time.sleep(0.25)
    raise TimeoutError(sid)


def level(session: dict, suffix: str) -> dict | None:
    for lv in session["report"]["levels"]:
        if lv["path"].endswith(suffix):
            return lv
    return None


class Report:
    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
        self.passed += ok
        self.failed += not ok


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8011)
    args = parser.parse_args()
    base = f"http://127.0.0.1:{args.port}"

    tmp = Path(tempfile.mkdtemp(prefix="cgdoctor-fixture-"))
    cg_root = tmp / "cgroup"
    proc_root = tmp / "proc"
    cg_root.mkdir()
    proc_root.mkdir()
    # 模拟 cgroup v2 根自身的 cpu 文件（真实 /sys/fs/cgroup 提供这些）。
    (cg_root / "cgroup.controllers").write_text("cpuset cpu io memory pids\n", encoding="utf-8")
    write_cpu_max(cg_root, "max 100000")
    (cg_root / "cpu.stat").write_text(
        "usage_usec 1000000\nnr_periods 5000\nnr_throttled 0\nthrottled_usec 0\n",
        encoding="utf-8",
    )
    print(f"[fixture] 临时根: {tmp}")

    env = os.environ.copy()
    env.update({
        "CGROUP_ROOT": str(cg_root),
        "PROC_ROOT": str(proc_root),
        "SAMPLE_MIN_INTERVAL": "0.2",
        "SAMPLE_MAX_INTERVAL": "60",
    })
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(args.port)],
        cwd=str(REPO), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        start_new_session=True,
    )
    try:
        health = wait_health(base)
        print(f"[fixture] uvicorn 已就绪: {health['status']} roots="
              f"{health['cgroup_root']} / {health['proc_root']}")
        r = Report()

        # ---------------- 场景 1：仅祖先组限流 ----------------
        print("\n=== 场景 1（模拟）：仅祖先组限流 ===")
        anc = cg_root / "cgdoctor-demo-ancestor"
        worker = anc / "worker"
        write_cpu_max(anc, "100000 100000")
        write_cpu_max(worker, "max 100000")
        kernel_anc = FakeKernel(anc, throttle=True)
        kernel_leaf = FakeKernel(worker, throttle=False)
        write_fake_proc(proc_root, 1001, "/cgdoctor-demo-ancestor/worker", 1234567, "fake_burn")

        s1 = create(base, 1001, 1.2, "fixture-ancestor")
        f1 = wait_session(base, s1["session_id"], 20)
        print(f"  report: {f1['report']['summary']}")
        for lv in f1["report"]["levels"]:
            print(f"    {lv['path']} ino={lv['ino']} max={lv['quota']['raw']} "
                  f"throttle_delta={lv['delta']['nr_throttled']}")
        leaf = level(f1, "ancestor/worker")
        ancestor = level(f1, "cgdoctor-demo-ancestor")
        r.check("S1 completed 且无需重测", f1["status"] == "completed", f"status={f1['status']}")
        r.check("叶子组新增限流=0", leaf and leaf["throttle_count"] == 0,
                f"got={leaf and leaf['throttle_count']}")
        r.check("祖先组新增限流>0", ancestor and (ancestor["throttle_count"] or 0) > 0,
                f"got={ancestor and ancestor['throttle_count']}")
        r.check("主限流级为祖先", f1["report"]["primary_level"] == ancestor["path"])
        r.check("祖先带整组口径说明", ancestor and "整组" in ancestor["accounting_note"])
        kernel_anc.stop()
        kernel_leaf.stop()

        # ---------------- 场景 2：同名组重建 ----------------
        print("\n=== 场景 2（模拟）：同名组重建 inode 变化 ===")
        rebuild = cg_root / "cgdoctor-demo-rebuild"
        app = rebuild / "app"
        hold = rebuild / "hold"
        write_cpu_max(app, "100000 100000")
        write_cpu_max(hold, "max 100000")
        kernel_app = FakeKernel(app, throttle=True, start_nr_periods=5000)
        write_fake_proc(proc_root, 1002, "/cgdoctor-demo-rebuild/app", 7654321, "fake_rebuild")
        ino_old = app.stat().st_ino

        s2 = create(base, 1002, 1.5, "fixture-rebuild-s1")
        ino_api_old = s2["sample1"]["levels"][0]["ino"]
        r.check("样本1 inode 与磁盘一致", ino_api_old == ino_old, f"{ino_api_old} vs {ino_old}")

        # 重建：旧目录改名保留，同名新建（新 inode），配额写回相同值
        kernel_app.stop()
        app_old = rebuild / "app.old"
        os.rename(app, app_old)
        app.mkdir(parents=True)
        write_cpu_max(app, "100000 100000")
        kernel_app = FakeKernel(app, throttle=True, start_nr_periods=9000)
        ino_new = app.stat().st_ino
        r.check("同名重建后 inode 改变", ino_new != ino_old, f"{ino_old} -> {ino_new}")

        f2 = wait_session(base, s2["session_id"], 20)
        print(f"  S1 status={f2['status']}")
        for m in f2["report"]["mismatches"]:
            print(f"    mismatch {m['code']} @ {m['level_path']}: {m['message']}")
        codes = [m["code"] for m in f2["report"]["mismatches"]]
        gid = next((m for m in f2["report"]["mismatches"]
                    if m["code"] == "group_identity_changed" and m["level_path"].endswith("/app")), None)
        r.check("S1 提示 retest_required", f2["status"] == "retest_required", f"codes={codes}")
        r.check("捕获 app 级同名重建身份不一致", gid is not None and
                gid["expected"]["ino"] == ino_old and gid["actual"]["ino"] == ino_new,
                f"codes={codes}")
        r.check("进程身份未变（无 process_identity_changed）",
                "process_identity_changed" not in codes)
        r.check("配额未变（无 quota_changed）", "quota_changed" not in codes)

        # 复测新会话
        s3 = create(base, 1002, 1.0, "fixture-rebuild-s2")
        f3 = wait_session(base, s3["session_id"], 20)
        app2 = level(f3, "rebuild/app")
        r.check("S2 复测 completed", f3["status"] == "completed", f"status={f3['status']}")
        r.check("复测报告 inode 为新 inode", app2 and app2["ino"] == ino_new)
        r.check("复测窗口 app 限流>0", app2 and (app2["throttle_count"] or 0) > 0,
                f"got={app2 and app2['throttle_count']}")
        kernel_app.stop()

        # ---------------- 并发：长会话等待时发起短会话 ----------------
        print("\n=== 并发验证：长会话等待期间发起其他诊断 ===")
        long_s = create(base, 1001, 2.5, "concurrent-long")
        time.sleep(0.6)
        short_s = create(base, 1002, 0.5, "concurrent-short")
        f_short = wait_session(base, short_s["session_id"], 10)
        _, long_mid = request("GET", base, f"/api/diagnostics/{long_s['session_id']}")
        r.check("短会话先完成", f_short["status"] == "completed", f"short={f_short['status']}")
        r.check("长会话此时仍在等待第二次采样", long_mid["status"] == "waiting_second_sample",
                f"long={long_mid['status']}")
        f_long = wait_session(base, long_s["session_id"], 10)
        r.check("长会话最终完成", f_long["status"] == "completed", f"long={f_long['status']}")

        # 错误路径
        status, body = request("POST", base, "/api/diagnostics",
                               {"pid": 99999999, "interval_seconds": 1.0})
        r.check("不存在的 PID 返回 404", status == 404 and body["detail"]["code"] == "process_not_found",
                f"http={status}")
        status, _ = request("POST", base, "/api/diagnostics",
                            {"pid": 1001, "interval_seconds": 0.01})
        r.check("间隔越界返回 422", status == 422, f"http={status}")
        status, openapi = request("GET", base, "/openapi.json")
        r.check("/openapi.json 可用且含中文标题",
                status == 200 and "cgroup" in openapi["info"]["title"],
                openapi.get("info", {}).get("title", ""))

        print(f"\n[fixture] 结果：{r.passed} 通过 / {r.failed} 失败；临时目录 {tmp}")
        return 1 if r.failed else 0
    finally:
        try:
            os.killpg(server.pid, signal.SIGTERM)
        except (ProcessLookupError, OSError):
            server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(server.pid, signal.SIGKILL)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())

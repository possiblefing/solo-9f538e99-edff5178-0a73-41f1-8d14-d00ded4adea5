#!/usr/bin/env python3
"""真实采样自检（无 Docker 也可运行）：

1. 在本机启动一个真实 CPU 烧负载（demo/burn_cpu.py，多进程忙等）；
2. 调用已运行的 cgroup-doctor API（默认 http://127.0.0.1:8000），
   以烧负载父进程的**真实 PID** 发起双采样诊断；
3. 等待主会话期间，再对一个 sleep 进程发起短间隔诊断，验证并发；
4. 打印真实逐级报告，并把报告 JSON 写入 examples/runtime/。

在 cgroup v2 且存在 CPU 配额的环境（例如本仓库的容器自测环境根组
cpu.max=200000/100000）中，加 ``--require-throttle`` 会断言窗口内
至少一级 ``nr_throttled`` 真实增长。

先启动服务：
    PYTHONPATH=/path/to/deps python3 -m uvicorn app.main:app --port 8000
然后：
    python3 scripts/real_sampling_check.py --require-throttle
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
RUNTIME_DIR = REPO / "examples" / "runtime"


def http(method: str, base: str, path: str, payload: dict | None = None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        base + path, data=data, method=method,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read().decode()
            ctype = resp.headers.get("Content-Type", "")
            if "application/json" in ctype:
                return resp.status, json.loads(body) if body else None
            return resp.status, body
    except urllib.error.HTTPError as exc:
        body = exc.read().decode()
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, body


def fetch_text(base: str, path: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(base.rstrip("/") + path, timeout=15) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def wait_health(base: str, timeout: float = 30) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            status, body = http("GET", base, "/healthz")
            if status == 200:
                return body
        except OSError:
            pass
        time.sleep(0.3)
    raise RuntimeError(f"API 未就绪: {base}")


def wait_session(base: str, sid: str, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        _, body = http("GET", base, f"/api/diagnostics/{sid}")
        if body["status"] != "waiting_second_sample":
            return body
        time.sleep(0.3)
    raise TimeoutError(sid)


def kill_process_group(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, OSError):
            proc.kill()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--interval", type=float, default=8.0)
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--duration", type=float, default=40.0)
    parser.add_argument("--require-throttle", action="store_true")
    args = parser.parse_args()

    health = wait_health(args.base_url)
    print(f"[real] /healthz: {json.dumps(health, ensure_ascii=False)}")
    assert health["status"] == "ok"

    docs_status, docs_html = fetch_text(args.base_url, "/docs")
    openapi_status, openapi = http("GET", args.base_url, "/openapi.json")
    print(f"[real] /docs HTTP {docs_status} (html {len(docs_html)} bytes, "
          f"SwaggerUI={'swagger-ui' in docs_html.lower()}); "
          f"/openapi.json HTTP {openapi_status} "
          f"title={openapi.get('info', {}).get('title') if isinstance(openapi, dict) else None}")
    assert docs_status == 200 and "swagger" in docs_html.lower()
    assert openapi_status == 200

    burner = subprocess.Popen(
        [sys.executable, str(REPO / "demo" / "burn_cpu.py"),
         "--workers", str(args.workers), "--duration", str(args.duration)],
        cwd=str(REPO), start_new_session=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    sleeper = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    failures: list[str] = []
    try:
        print(f"[real] 真实烧负载 PID={burner.pid} workers={args.workers}；预热 2s ...")
        time.sleep(2.0)

        status, session = http("POST", args.base_url, "/api/diagnostics",
                               {"pid": burner.pid, "interval_seconds": args.interval,
                                "note": "real-sampling-check"})
        assert status == 201, f"create failed {status}: {session}"
        sid = session["session_id"]
        print(f"[real] 主会话 {sid} 已创建；样本1 链: "
              f"{[lv['path'] for lv in session['sample1']['levels']]}")
        for lv in session["sample1"]["levels"]:
            print(f"    sample1 {lv['path']} ino={lv['ino']} max={lv['quota']['raw']} "
                  f"nr_throttled={lv['counters'].get('nr_throttled')}")

        # 并发：主会话等待期间，对 sleeper 发起 2s 短诊断
        time.sleep(0.5)
        _, short = http("POST", args.base_url, "/api/diagnostics",
                        {"pid": sleeper.pid, "interval_seconds": 2.0,
                         "note": "concurrent-real-check"})
        short_final = wait_session(args.base_url, short["session_id"], timeout=15)
        _, mid = http("GET", args.base_url, f"/api/diagnostics/{sid}")
        print(f"[real] 并发短会话 {short['session_id']} => {short_final['status']}；"
              f"主会话此时 status={mid['status']}")
        if short_final["status"] != "completed":
            failures.append(f"并发短会话状态异常: {short_final['status']}")
        if mid["status"] != "waiting_second_sample":
            failures.append(f"主会话在短会话完成后不应已结束: {mid['status']}")

        final = wait_session(args.base_url, sid, timeout=args.interval + 30)
        print("\n[real] 主会话最终状态:", final["status"])
        report = final.get("report") or {}
        print("[real] 结论:", report.get("summary"))
        for lv in report.get("levels", []):
            d = lv["delta"]
            print(f"    L{lv['depth']} {lv['path']} role={lv['role']} ino={lv['ino']} "
                  f"max={lv['quota']['raw']} effective_cpus={lv['quota']['effective_cpus']} "
                  f"throttle_delta={d.get('nr_throttled')} "
                  f"periods_delta={d.get('nr_periods')} "
                  f"throttled_usec_delta={d.get('throttled_usec')} "
                  f"ratio={lv.get('throttled_period_ratio')}")
        for mm in report.get("mismatches", []):
            print(f"    mismatch {mm['code']}: {mm['message']}")

        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        out = RUNTIME_DIR / "real-sampling-report.json"
        out.write_text(json.dumps(final, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[real] 报告已保存: {out}")

        if final["status"] != "completed":
            failures.append(f"主会话状态为 {final['status']}（期望 completed）")
        if not report.get("levels"):
            failures.append("报告缺少逐级 levels")
        throttle_levels = [lv for lv in report.get("levels", []) if (lv["throttle_count"] or 0) > 0]
        if args.require_throttle and not throttle_levels:
            failures.append("--require-throttle：窗口内没有任何一级 nr_throttled 增长")
        else:
            print(f"[real] 窗口内限流级别: {[lv['path'] for lv in throttle_levels]}")

        # 烧负载子进程输出（确认负载确实在跑）
        try:
            burner_out = burner.stdout.read(4000) if burner.stdout else ""
            if burner_out:
                print("[real] burn_cpu 输出片段:\n" + burner_out.decode(errors="replace")[:800])
        except Exception:
            pass
    finally:
        kill_process_group(burner)
        kill_process_group(sleeper)

    if failures:
        print("\n[real] 自检失败:")
        for f in failures:
            print("  -", f)
        return 1
    print("\n[real] 真实采样自检通过 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

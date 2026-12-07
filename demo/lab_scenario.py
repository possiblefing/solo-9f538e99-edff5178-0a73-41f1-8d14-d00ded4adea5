#!/usr/bin/env python3
"""cgroup-doctor 样例演示（设计在 Docker Compose 的 privileged `demo-lab`
服务中运行，也可在具备 root 与 cgroup v2 的裸机上直接运行）。

两个样例场景：

场景 1 —— 仅祖先组限流
    <root>/cgdoctor-demo-ancestor/          cpu.max = 100000 100000（1 核）
    <root>/cgdoctor-demo-ancestor/worker/   cpu.max = max 100000（不限额）
    4 个忙等 worker 运行在 worker 组。
    预期 API 报告：worker（进程所在组）新增限流 0；ancestor（祖先组）
    新增限流 > 0，且每级标注整组统计口径，会话 status=completed。

场景 2 —— 同名组重建
    <root>/cgdoctor-demo-rebuild/app/  （inode X，cpu.max=100000 100000）
    目标进程持续运行在 app 中。第一个诊断会话的两次采样之间：
      把进程树移到 hold -> 删除 app -> 以同名 app 重建（inode Y）
      -> 写回**相同**配额 -> 把同一进程树移回新 app。
    预期 S1：status=retest_required，mismatches 含 group_identity_changed
    （inode X -> Y），且进程身份、配额均未变；随后对新组发起 S2 复测，
    得到 completed 且 app 级新增限流 > 0。

场景 3 —— 多容器同轮合并（值班员同时查多个容器）
    <root>/cgdoctor-demo-batch/           cpu.max = 200000 100000（2 核）
    <root>/cgdoctor-demo-batch/w1..w3/    cpu.max = max 100000，各跑 2 个忙等 worker
    对 3 个烧负载进程同时发起诊断（相同间隔、到点相近），并立即取消其中 1 个。
    预期：其余 2 个会话合在同一轮完成第二次采样，共同祖先
    /cgdoctor-demo-batch 与根组的 cpu.stat 全轮只读一次（GET /api/rounds
    可见 cpu_stat_reads = 2 共享级 + 2 私有叶子 = 4，未合并需 6 次）；
    被取消的会话保持 cancelled；祖先组限流增量 > 0（6 核需求 > 2 核配额）。

退出码 0 表示全部断言通过。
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

HERE = Path(__file__).resolve().parent
BURN_SCRIPT = HERE / "burn_cpu.py"

PREFIX = os.environ.get("DEMO_PREFIX", "cgdoctor-demo")


# --------------------------------------------------------------------------- #
# 极简 HTTP 客户端（标准库，避免演示镜像额外依赖）
# --------------------------------------------------------------------------- #
def http_request(method: str, base_url: str, path: str, payload: dict | None = None,
                 timeout: float = 10.0):
    url = base_url.rstrip("/") + path
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            return resp.status, json.loads(body) if body else None
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            parsed = {"raw": body}
        return exc.code, parsed


def wait_health(base_url: str, timeout: float = 40.0) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            status, body = http_request("GET", base_url, "/healthz", timeout=5)
            if status == 200 and isinstance(body, dict):
                return body
        except (urllib.error.URLError, OSError) as exc:
            last = exc
        time.sleep(0.5)
    raise RuntimeError(f"API 在 {timeout}s 内未就绪: {last}")


def create_session(base_url: str, pid: int, interval: float, note: str) -> dict:
    status, body = http_request(
        "POST", base_url, "/api/diagnostics",
        {"pid": pid, "interval_seconds": interval, "note": note},
    )
    if status not in (200, 201):
        raise RuntimeError(f"创建诊断会话失败 HTTP {status}: {json.dumps(body, ensure_ascii=False)}")
    return body


def wait_session(base_url: str, sid: str, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status, body = http_request("GET", base_url, f"/api/diagnostics/{sid}")
        if status != 200:
            raise RuntimeError(f"查询会话 {sid} 失败 HTTP {status}: {body}")
        if body["status"] not in ("waiting_second_sample",):
            return body
        time.sleep(0.5)
    raise TimeoutError(f"会话 {sid} 在 {timeout}s 内未完成")


# --------------------------------------------------------------------------- #
# cgroup v2 操作（演示环境内以 root + privileged 运行，可写宿主 cgroup 根）
# --------------------------------------------------------------------------- #
class CgLab:
    def __init__(self, root: str) -> None:
        self.root = root
        self.created_dirs: list[str] = []
        self.burn_procs: list[subprocess.Popen] = []
        self.log_handles: list = []

    def path(self, *parts: str) -> str:
        return os.path.join(self.root, *parts)

    def read(self, path: str) -> str | None:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                return handle.read().strip()
        except OSError:
            return None

    def write(self, path: str, content: str) -> None:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)

    def mkdir(self, path: str) -> None:
        os.makedirs(path, exist_ok=True)
        if path not in self.created_dirs:
            self.created_dirs.append(path)

    def rmdir(self, path: str, retries: int = 20) -> None:
        for attempt in range(retries):
            try:
                os.rmdir(path)
                if path in self.created_dirs:
                    self.created_dirs.remove(path)
                return
            except OSError as exc:
                if attempt == retries - 1:
                    raise
                if getattr(exc, "errno", None) in (16, 39):  # EBUSY / ENOTEMPTY
                    time.sleep(0.3)
                else:
                    raise

    def ensure_cpu_controller(self, cgdir: str) -> None:
        """在父组的 subtree_control 中启用 cpu，子组才会出现 cpu.max/cpu.stat。"""
        control = os.path.join(cgdir, "cgroup.subtree_control")
        current = (self.read(control) or "").split()
        if "cpu" not in current:
            self.write(control, "+cpu")

    def set_cpu_max(self, cgdir: str, quota_us: int | None, period_us: int = 100_000) -> None:
        quota = "max" if quota_us is None else str(quota_us)
        self.write(os.path.join(cgdir, "cpu.max"), f"{quota} {period_us}")

    @staticmethod
    def inode(path: str) -> int:
        return os.stat(path).st_ino

    def nr_throttled(self, cgdir: str) -> int | None:
        raw = self.read(os.path.join(cgdir, "cpu.stat")) or ""
        for line in raw.splitlines():
            if line.startswith("nr_throttled "):
                try:
                    return int(line.split()[1])
                except (IndexError, ValueError):
                    return None
        return None

    def move_pid(self, pid: int, cgdir: str) -> None:
        self.write(os.path.join(cgdir, "cgroup.procs"), str(pid))

    def descendant_pids(self, pid: int) -> set[int]:
        found: set[int] = set()
        stack = [pid]
        while stack:
            cur = stack.pop()
            task_dir = f"/proc/{cur}/task"
            try:
                tids = os.listdir(task_dir)
            except OSError:
                continue
            for tid in tids:
                children_file = os.path.join(task_dir, tid, "children")
                raw = self.read(children_file)
                if not raw:
                    continue
                for token in raw.split():
                    try:
                        child = int(token)
                    except ValueError:
                        continue
                    if child not in found:
                        found.add(child)
                        stack.append(child)
        return found

    def move_tree(self, pid: int, cgdir: str) -> None:
        """把进程及其所有子孙进程迁移进 cgroup（cgroup.procs 按线程组迁移）。"""
        pids = sorted(self.descendant_pids(pid), reverse=True)
        for child in pids:
            try:
                self.move_pid(child, cgdir)
            except OSError:
                pass
        self.move_pid(pid, cgdir)

    def wait_procs_empty(self, cgdir: str, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        procs_file = os.path.join(cgdir, "cgroup.procs")
        while time.monotonic() < deadline:
            if not (self.read(procs_file) or "").strip():
                return
            time.sleep(0.2)
        raise RuntimeError(f"{cgdir}/cgroup.procs 仍非空，无法删除组")

    def start_burner(self, workers: int, duration: float, cgroup: str | None) -> subprocess.Popen:
        cmd = [
            sys.executable,
            str(BURN_SCRIPT),
            "--workers", str(workers),
            "--duration", str(duration),
        ]
        if cgroup:
            cmd += ["--cgroup", cgroup]
        log_path = Path("/tmp") / f"cgdoctor-burn-{os.getpid()}-{int(time.time()*1000)}.log"
        log_handle = open(log_path, "wb")  # noqa: SIM115 - cleanup 时关闭
        self.log_handles.append(log_handle)
        proc = subprocess.Popen(
            cmd,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            cwd=str(HERE.parent),
        )
        self.burn_procs.append(proc)
        print(f"  [lab] 启动烧负载 PID={proc.pid} workers={workers} log={log_path}")
        return proc

    def kill_burners(self) -> None:
        for proc in self.burn_procs:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except OSError:
                    proc.kill()
        for proc in self.burn_procs:
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()

    def cleanup(self) -> None:
        self.kill_burners()
        for handle in self.log_handles:
            try:
                handle.close()
            except OSError:
                pass
        time.sleep(0.5)
        for path in reversed(self.created_dirs):
            try:
                self.wait_procs_empty(path, timeout=2.0)
            except RuntimeError:
                pass
            try:
                self.rmdir(path, retries=5)
                print(f"  [cleanup] 删除 cgroup {path}")
            except OSError as exc:
                print(f"  [cleanup][warn] 无法删除 {path}: {exc}")


# --------------------------------------------------------------------------- #
# 断言收集
# --------------------------------------------------------------------------- #
class Checks:
    def __init__(self, scenario: str) -> None:
        self.scenario = scenario
        self.passed = 0
        self.failed = 0

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        mark = "PASS" if ok else "FAIL"
        print(f"  [{mark}] {name}" + (f" — {detail}" if detail else ""))
        if ok:
            self.passed += 1
        else:
            self.failed += 1
        return ok


def level_by_path(session: dict, suffix: str) -> dict | None:
    report = session.get("report") or {}
    for level in report.get("levels", []):
        if level["path"].endswith(suffix):
            return level
    return None


def print_report(session: dict) -> None:
    report = session.get("report") or {}
    print(f"  [report] status={session['status']} retest_required={report.get('retest_required')}")
    print(f"  [report] summary: {report.get('summary')}")
    for level in report.get("levels", []):
        d = level["delta"]
        print(
            f"    - depth={level['depth']} role={level['role']} path={level['path']} "
            f"ino={level['ino']} quota={level['quota']['raw']} "
            f"throttle_delta={d.get('nr_throttled')} "
            f"periods_delta={d.get('nr_periods')} "
            f"throttled_usec_delta={d.get('throttled_usec')} "
            f"ratio={level.get('throttled_period_ratio')}"
        )
    for mismatch in report.get("mismatches", []):
        print(f"    [mismatch:{mismatch['code']}] {mismatch['level_path']}: {mismatch['message']}")


# --------------------------------------------------------------------------- #
# 场景 1
# --------------------------------------------------------------------------- #
def scenario_ancestor_only(base_url: str, lab: CgLab, interval: float) -> Checks:
    checks = Checks("仅祖先组限流")
    print("\n=== 场景 1：仅祖先组限流（ancestor 有配额，leaf 无限额） ===")
    anc = lab.path(f"{PREFIX}-ancestor")
    worker = os.path.join(anc, "worker")

    lab.mkdir(anc)
    lab.mkdir(worker)
    lab.ensure_cpu_controller(lab.root)
    lab.ensure_cpu_controller(anc)
    lab.set_cpu_max(anc, 100_000)          # 100ms/100ms => 1 核
    lab.set_cpu_max(worker, None)           # max => 不限
    print(f"  [setup] {anc}/cpu.max = 100000 100000（1 核，祖先）")
    print(f"  [setup] {worker}/cpu.max = max 100000（进程所在组，无限额）")

    burner = lab.start_burner(workers=4, duration=30, cgroup=worker)
    pid = burner.pid
    time.sleep(2.0)  # 让负载先跑起来并产生限流
    lab.move_tree(pid, worker)  # 兜底迁移 worker 子进程树

    anc_before = lab.nr_throttled(anc)
    session = create_session(base_url, pid, interval, "demo-ancestor-only")
    sid = session["session_id"]
    print(f"  [api] 会话已创建 sid={sid} pid={pid} interval={interval}s；sample1 链: "
          f"{[lv['path'] for lv in session['sample1']['levels']]}")
    final = wait_session(base_url, sid, timeout=interval + 30)
    anc_after = lab.nr_throttled(anc)
    print_report(final)

    checks.check("会话最终 completed（无身份/配额不一致）",
                 final["status"] == "completed" and not final["report"]["retest_required"],
                 f"status={final['status']}")

    leaf = level_by_path(final, f"{PREFIX}-ancestor/worker")
    ancestor = level_by_path(final, f"{PREFIX}-ancestor")
    checks.check("报告包含进程所在组 worker 级", leaf is not None)
    checks.check("报告包含祖先组 ancestor 级", ancestor is not None)

    if leaf:
        checks.check("进程所在组 worker 窗口内新增限流为 0（leaf 无配额）",
                     (leaf["throttle_count"] or 0) == 0,
                     f"throttle_count={leaf['throttle_count']}")
        checks.check("worker 配额指纹为 max（无限额）",
                     leaf["quota"]["unlimited"] is True and leaf["quota"]["quota_us"] is None,
                     f"cpu.max={leaf['quota']['raw']}")
        checks.check("每级标注整组统计口径",
                     leaf["count_scope"] == "cgroup_whole_group" and bool(leaf["accounting_note"]))
    if ancestor:
        checks.check("祖先组 ancestor 窗口内新增限流 > 0",
                     (ancestor["throttle_count"] or 0) > 0,
                     f"throttle_count={ancestor['throttle_count']}")
        checks.check("祖先组配额为 1 核（100000/100000）",
                     ancestor["quota"]["quota_us"] == 100_000
                     and ancestor["quota"]["period_us"] == 100_000
                     and ancestor["quota"]["effective_cpus"] == 1.0,
                     f"quota={ancestor['quota']}")
        checks.check("祖先级 role=ancestor 且带整组说明",
                     ancestor["role"] == "ancestor" and "整组" in ancestor["accounting_note"])
        checks.check("报告主限流级定位到祖先组",
                     final["report"]["primary_level"] == ancestor["path"],
                     f"primary={final['report'].get('primary_level')}")

    checks.check("内核原始 cpu.stat 交叉验证：祖先 nr_throttled 确实增长",
                 anc_before is not None and anc_after is not None and anc_after > anc_before,
                 f"raw nr_throttled {anc_before} -> {anc_after}")

    lab.kill_burners()
    return checks


# --------------------------------------------------------------------------- #
# 场景 2
# --------------------------------------------------------------------------- #
def scenario_rebuild_same_name(base_url: str, lab: CgLab, interval: float) -> Checks:
    checks = Checks("同名组重建")
    print("\n=== 场景 2：同名 cgroup 重建（路径不变、inode 改变） ===")
    base = lab.path(f"{PREFIX}-rebuild")
    app = os.path.join(base, "app")
    hold = os.path.join(base, "hold")

    lab.mkdir(base)
    lab.mkdir(app)
    lab.mkdir(hold)
    lab.ensure_cpu_controller(lab.root)
    lab.ensure_cpu_controller(base)
    lab.set_cpu_max(app, 100_000)
    lab.set_cpu_max(hold, None)
    print(f"  [setup] {app}（同名组）cpu.max=100000 100000；临时迁移组 {hold}")

    burner = lab.start_burner(workers=4, duration=60, cgroup=app)
    pid = burner.pid
    time.sleep(2.0)
    lab.move_tree(pid, app)
    inode_old = lab.inode(app)
    print(f"  [setup] 目标进程 pid={pid} 位于旧 app inode={inode_old}")

    s1 = create_session(base_url, pid, interval, "demo-rebuild-s1")
    sid1 = s1["session_id"]
    sample1_ino = s1["sample1"]["levels"][0]["ino"]
    print(f"  [api] S1 sid={sid1} 已取样本 1，API 记录 app ino={sample1_ino}")
    checks.check("API 样本 1 记录的 inode 与磁盘一致", sample1_ino == inode_old,
                 f"api={sample1_ino} disk={inode_old}")

    # ---- 在第二次采样前执行同名组重建 -------------------------------------
    print("  [rebuild] 迁移进程树到 hold ...")
    lab.move_tree(pid, hold)
    lab.wait_procs_empty(app)
    print("  [rebuild] 删除旧 app 并以同名重建 ...")
    lab.rmdir(app)
    lab.mkdir(app)
    lab.set_cpu_max(app, 100_000)  # 刻意写回完全相同的配额
    inode_new = lab.inode(app)
    print(f"  [rebuild] 新 app inode={inode_new}（同名、同配额）；把进程树移回 ...")
    lab.move_tree(pid, app)

    checks.check("重建后同名目录 inode 确实变化", inode_new != inode_old,
                 f"{inode_old} -> {inode_new}")

    final1 = wait_session(base_url, sid1, timeout=interval + 30)
    print_report(final1)
    codes = [m["code"] for m in (final1["report"] or {}).get("mismatches", [])]
    gid_mm = next(
        (m for m in (final1["report"] or {}).get("mismatches", [])
         if m["code"] == "group_identity_changed" and (m.get("level_path") or "").endswith("/app")),
        None,
    )
    checks.check("S1 判定 retest_required",
                 final1["status"] == "retest_required"
                 and final1["report"]["retest_required"] is True,
                 f"status={final1['status']} codes={codes}")
    checks.check("mismatch 包含 app 级 group_identity_changed", gid_mm is not None,
                 f"codes={codes}")
    if gid_mm:
        expected_ino = (gid_mm.get("expected") or {}).get("ino")
        actual_ino = (gid_mm.get("actual") or {}).get("ino")
        checks.check("mismatch 记录 inode 旧->新 与实测一致",
                     expected_ino == inode_old and actual_ino == inode_new,
                     f"report {expected_ino} -> {actual_ino}; disk {inode_old} -> {inode_new}")
    checks.check("进程身份保持一致（同一 PID/starttime，不应报 process_identity_changed）",
                 "process_identity_changed" not in codes and "second_sample_failed" not in codes,
                 f"codes={codes}")
    checks.check("配额保持一致（不应报 quota_changed）",
                 "quota_changed" not in codes, f"codes={codes}")

    # ---- 对重建后的新组发起 S2 复测，应得到有效报告 -----------------------
    time.sleep(1.0)
    s2 = create_session(base_url, pid, 4.0, "demo-rebuild-s2-retest")
    sid2 = s2["session_id"]
    print(f"  [api] S2（复测）sid={sid2} interval=4s，基于重建后的新 app")
    final2 = wait_session(base_url, sid2, timeout=4 + 30)
    print_report(final2)
    app2 = level_by_path(final2, f"{PREFIX}-rebuild/app")
    checks.check("S2 复测 completed（新组身份稳定）",
                 final2["status"] == "completed" and not final2["report"]["retest_required"],
                 f"status={final2['status']} mismatches="
                 f"{[m['code'] for m in (final2['report'] or {}).get('mismatches', [])]}")
    if app2:
        checks.check("S2 中新 app 窗口内新增限流 > 0（4 worker / 1 核配额）",
                     (app2["throttle_count"] or 0) > 0,
                     f"throttle_count={app2['throttle_count']}")
        checks.check("S2 记录的 app inode 为重建后的新 inode",
                     app2["ino"] == inode_new, f"api ino={app2['ino']} disk={inode_new}")

    lab.kill_burners()
    return checks


# --------------------------------------------------------------------------- #
# 场景 3：多容器同轮合并
# --------------------------------------------------------------------------- #
def scenario_batch_round_merge(base_url: str, lab: CgLab, interval: float) -> Checks:
    checks = Checks("多容器同轮合并")
    print("\n=== 场景 3：多容器同轮合并（共同祖先 cpu.stat 全轮只读一次） ===")
    batch = lab.path(f"{PREFIX}-batch")
    leaves = {name: os.path.join(batch, name) for name in ("w1", "w2", "w3")}

    lab.mkdir(batch)
    lab.ensure_cpu_controller(lab.root)
    lab.ensure_cpu_controller(batch)
    lab.set_cpu_max(batch, 200_000)  # 2 核，6 个 worker 的需求必然触发限流
    pids: dict[str, int] = {}
    for name, leaf in leaves.items():
        lab.mkdir(leaf)
        lab.set_cpu_max(leaf, None)
        burner = lab.start_burner(workers=2, duration=interval + 60, cgroup=leaf)
        pids[name] = burner.pid
    time.sleep(2.0)
    for name, leaf in leaves.items():
        lab.move_tree(pids[name], leaf)
    print(f"  [setup] 祖先 {batch} cpu.max=200000 100000（2 核）；"
          f"3 个叶子各 2 worker，pids={pids}")

    # 同时发起 3 个诊断（相同间隔、到点相近），随后立即取消第 2 个。
    sids = {
        name: create_session(base_url, pid, interval, f"demo-batch-{name}")["session_id"]
        for name, pid in pids.items()
    }
    victim = sids["w2"]
    survivors = [sids["w1"], sids["w3"]]
    status, cancel_body = http_request("POST", base_url, f"/api/diagnostics/{victim}/cancel")
    checks.check("轮内取消 1 个会话立即生效",
                 status == 200 and cancel_body.get("status") == "cancelled",
                 f"http={status} status={cancel_body.get('status')}")

    finals = [wait_session(base_url, sid, timeout=interval + 30) for sid in survivors]
    for final in finals:
        print_report(final)
    _, victim_after = http_request("GET", base_url, f"/api/diagnostics/{victim}")

    checks.check("同轮其余 2 个会话 completed",
                 all(f["status"] == "completed" for f in finals),
                 f"statuses={[f['status'] for f in finals]}")
    checks.check("已取消的会话保持 cancelled（轮次执行后未复活）",
                 victim_after.get("status") == "cancelled",
                 f"status={victim_after.get('status')}")

    status, rounds = http_request("GET", base_url, "/api/rounds")
    merge_round = next(
        (r for r in (rounds or []) if set(survivors) <= set(r["member_session_ids"])), None
    )
    checks.check("GET /api/rounds 可见合并轮次", status == 200 and merge_round is not None,
                 f"http={status} rounds={len(rounds or [])}")
    if merge_round:
        print(f"  [round] id={merge_round['round_id']} members={merge_round['member_session_ids']} "
              f"shared={merge_round['shared_level_paths']} "
              f"cpu_stat_reads={merge_round['cpu_stat_reads']} "
              f"duration={merge_round['duration_seconds']}s")
        checks.check("其余 2 个会话合在同一轮（成员恰为 2 个幸存会话）",
                     sorted(merge_round["member_session_ids"]) == sorted(survivors),
                     f"members={merge_round['member_session_ids']}")
        batch_suffix = f"{PREFIX}-batch"
        shared = merge_round["shared_level_paths"]
        checks.check("共同祖先与根组为共享级（只读一次）",
                     any(p.endswith(batch_suffix) for p in shared) and "/" in shared,
                     f"shared={shared}")
        checks.check("公共祖先 cpu.stat 全轮只读一次（2 共享级 + 2 私有叶子 = 4 次，未合并需 6 次）",
                     merge_round["cpu_stat_reads"] == 4,
                     f"cpu_stat_reads={merge_round['cpu_stat_reads']}")

    anc_views = [level_by_path(f, f"{PREFIX}-batch") for f in finals]
    checks.check("每个会话各自算出祖先组限流增量 > 0（共享读数、各自首采基线）",
                 all(v and (v["throttle_count"] or 0) > 0 for v in anc_views),
                 f"deltas={[v and v['throttle_count'] for v in anc_views]}")
    elapsed = [f["report"]["elapsed_seconds"] for f in finals if f.get("report")]
    checks.check("各会话实际间隔按各自首采计算（均 >= 请求间隔）",
                 len(elapsed) == 2 and all(e >= interval for e in elapsed),
                 f"elapsed={elapsed}")

    lab.kill_burners()
    return checks


# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="cgroup-doctor 样例演示")
    parser.add_argument("--base-url",
                        default=os.environ.get("API_BASE", "http://cgroup-doctor:8000"))
    parser.add_argument("--root",
                        default=os.environ.get("CGROUP_ROOT", "/sys/fs/cgroup"))
    parser.add_argument("--interval", type=float,
                        default=float(os.environ.get("DEMO_INTERVAL", "8")))
    args = parser.parse_args(argv)

    print("=" * 78)
    print("cgroup-doctor 样例演示：仅祖先组限流 + 同名组重建 + 多容器同轮合并")
    print(f"API={args.base_url}  CGROUP_ROOT={args.root}  interval={args.interval}s")
    print(f"Swagger UI: {args.base_url}/docs")
    print("=" * 78)

    health = wait_health(args.base_url)
    print(f"[preflight] /healthz => {json.dumps(health, ensure_ascii=False)}")
    if not health.get("cgroup_v2_root_detected"):
        print("[preflight][FATAL] CGROUP_ROOT 下没有 cgroup.controllers，"
              "这不是 cgroup v2 根；请检查挂载（应为宿主 /sys/fs/cgroup）。")
        return 2

    lab = CgLab(args.root)
    probe = lab.path(f".{PREFIX}-preflight-{os.getpid()}")
    try:
        lab.mkdir(probe)
        lab.rmdir(probe)
    except OSError as exc:
        print(f"[preflight][FATAL] cgroup 根不可写（{exc}）。演示 lab 需要 privileged + "
              f"把宿主 cgroup v2 以 rw 挂载到 {args.root}。")
        return 2

    all_checks: list[Checks] = []
    scenario_errors = 0
    try:
        all_checks.append(scenario_ancestor_only(args.base_url, lab, args.interval))
    except Exception as exc:  # noqa: BLE001
        scenario_errors += 1
        print(f"[scenario1][ERROR] {type(exc).__name__}: {exc}")
    finally:
        lab.cleanup()

    # 场景 2 复用同一个 lab（cleanup 已清空场景 1 的组与负载）
    try:
        all_checks.append(scenario_rebuild_same_name(args.base_url, lab, args.interval))
    except Exception as exc:  # noqa: BLE001
        scenario_errors += 1
        print(f"[scenario2][ERROR] {type(exc).__name__}: {exc}")
    finally:
        lab.cleanup()

    # 场景 3：多容器同轮合并（共同祖先只读一次 + 轮内取消不影响其余会话）
    try:
        all_checks.append(scenario_batch_round_merge(args.base_url, lab, args.interval))
    except Exception as exc:  # noqa: BLE001
        scenario_errors += 1
        print(f"[scenario3][ERROR] {type(exc).__name__}: {exc}")
    finally:
        lab.cleanup()

    total_pass = sum(c.passed for c in all_checks)
    total_fail = sum(c.failed for c in all_checks)
    print("\n" + "=" * 78)
    print(f"演示结果：{total_pass} 项通过，{total_fail} 项失败，场景异常 {scenario_errors} 个")
    for c in all_checks:
        print(f"  - {c.scenario}: {c.passed} passed / {c.failed} failed")
    print("=" * 78)
    return 1 if total_fail or scenario_errors or not all_checks else 0


if __name__ == "__main__":
    raise SystemExit(main())

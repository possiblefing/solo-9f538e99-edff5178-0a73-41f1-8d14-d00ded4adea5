"""FastAPI 路由层测试：会话生命周期、校验、并发与重建提示。"""

from __future__ import annotations

import time

from tests.conftest import wait_session
from tests.fakefs import FakeFS


def test_health_and_docs(client):
    resp = client.get("/healthz")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["cgroup_v2_root_detected"] is True  # FakeFS 写了 cgroup.controllers
    assert "cpu" in (body["cgroup_controllers"] or "")

    assert client.get("/docs").status_code == 200
    openapi = client.get("/openapi.json").json()
    assert "cgroup" in openapi["info"]["title"]
    post_op = openapi["paths"]["/api/diagnostics"]["post"]
    schema_ref = post_op["requestBody"]["content"]["application/json"]["schema"]
    assert "$ref" in schema_ref or "properties" in schema_ref

    root = client.get("/", follow_redirects=False)
    assert root.status_code in (302, 307) and root.headers["location"] == "/docs"


def test_health_detects_missing_controllers(tmp_path):
    from fastapi.testclient import TestClient

    from app.config import Settings
    from app.main import create_app

    empty_cg = tmp_path / "bare-cg"
    empty_cg.mkdir()
    empty_proc = tmp_path / "bare-proc"
    empty_proc.mkdir()
    app = create_app(Settings(cgroup_root=str(empty_cg), proc_root=str(empty_proc)))
    with TestClient(app) as c:
        body = c.get("/healthz").json()
        assert body["cgroup_v2_root_detected"] is False
        assert body["cgroup2_magic"] is False


def test_create_validation_errors(client):
    assert client.post("/api/diagnostics", json={"pid": 0, "interval_seconds": 1}).status_code == 422
    assert client.post("/api/diagnostics", json={"pid": 1, "interval_seconds": 0}).status_code == 422
    resp = client.post("/api/diagnostics", json={"pid": 1, "interval_seconds": 9999})
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "interval_out_of_range"


def test_unknown_pid_returns_404(client):
    resp = client.post("/api/diagnostics", json={"pid": 999999, "interval_seconds": 0.5})
    assert resp.status_code == 404
    assert resp.json()["detail"]["code"] == "process_not_found"


def test_single_inspect_endpoint(client, fakefs: FakeFS):
    fakefs.write_cpu_max("/svc/app", "100000 100000")
    fakefs.stat_defaults("/svc/app", nr_throttled=2)
    fakefs.write_proc(2001, "/svc/app", starttime=7)
    resp = client.get("/api/pids/2001/cgroup-tree")
    assert resp.status_code == 200
    data = resp.json()
    assert data["cgroup_path"] == "/svc/app"
    assert data["levels"][0]["quota"]["effective_cpus"] == 1.0
    assert data["levels"][0]["counters"]["nr_throttled"] == 2

    assert client.get("/api/pids/999999/cgroup-tree").status_code == 404


def test_full_session_ancestor_throttling_over_http(client, fakefs: FakeFS):
    anc = "/cgdoctor-demo-ancestor"
    leaf = f"{anc}/worker"
    fakefs.write_cpu_max(anc, "100000 100000")
    fakefs.write_cpu_max(leaf, "max 100000")
    fakefs.stat_defaults(anc, nr_periods=100, nr_throttled=0)
    fakefs.stat_defaults(leaf, nr_periods=100, nr_throttled=0)
    fakefs.write_proc(3001, leaf, starttime=42)

    resp = client.post("/api/diagnostics", json={"pid": 3001, "interval_seconds": 0.3})
    assert resp.status_code == 201, resp.text
    session = resp.json()
    sid = session["session_id"]
    assert session["status"] == "waiting_second_sample"
    assert session["sample1"]["levels"][0]["path"] == leaf

    # 窗口内内核计数增长
    time.sleep(0.05)
    fakefs.write_cpu_stat(anc, usage_usec=4_000_000, user_usec=3_000_000, system_usec=1_000_000,
                          nr_periods=104, nr_throttled=4, throttled_usec=360_000,
                          nr_bursts=0, burst_usec=0)

    final = wait_session(client, sid)
    assert final["status"] == "completed"
    report = final["report"]
    assert report["retest_required"] is False
    assert report["primary_level"] == anc
    anc_view = next(lv for lv in report["levels"] if lv["path"] == anc)
    leaf_view = next(lv for lv in report["levels"] if lv["path"] == leaf)
    assert anc_view["throttle_count"] == 4
    assert leaf_view["throttle_count"] == 0
    assert final["sample2"] is not None and final["sample2"]["pid"] == 3001

    listing = client.get("/api/diagnostics").json()
    assert any(item["session_id"] == sid for item in listing)

    assert client.get(f"/api/diagnostics/{sid}").status_code == 200
    assert client.get("/api/diagnostics/nope").status_code == 404


def test_rebuild_during_window_returns_retest(client, fakefs: FakeFS):
    cg_path = "/cgdoctor-rebuild/app"
    fakefs.write_cpu_max(cg_path, "100000 100000")
    fakefs.stat_defaults(cg_path)
    fakefs.write_proc(3002, cg_path, starttime=77)

    resp = client.post("/api/diagnostics", json={"pid": 3002, "interval_seconds": 0.5})
    sid = resp.json()["session_id"]
    old_ino = resp.json()["sample1"]["levels"][0]["ino"]

    new_ino = fakefs.rebuild_same_name(cg_path, cpu_max_raw="100000 100000",
                                       stat_values={
                                           "usage_usec": 1, "user_usec": 1, "system_usec": 0,
                                           "nr_periods": 1, "nr_throttled": 0,
                                           "throttled_usec": 0, "nr_bursts": 0, "burst_usec": 0,
                                       })
    assert new_ino != old_ino

    final = wait_session(client, sid)
    assert final["status"] == "retest_required"
    codes = {m["code"] for m in final["report"]["mismatches"]}
    assert "group_identity_changed" in codes
    assert "quota_changed" not in codes
    assert "process_identity_changed" not in codes


def test_concurrent_sessions_do_not_block_each_other(client, fakefs: FakeFS):
    fakefs.write_cpu_max("/a/leaf", "max 100000")
    fakefs.stat_defaults("/a/leaf")
    fakefs.write_proc(4001, "/a/leaf", starttime=1)
    fakefs.write_cpu_max("/b/leaf", "max 100000")
    fakefs.stat_defaults("/b/leaf")
    fakefs.write_proc(4002, "/b/leaf", starttime=2)

    long_resp = client.post("/api/diagnostics", json={"pid": 4001, "interval_seconds": 1.0})
    long_sid = long_resp.json()["session_id"]
    time.sleep(0.15)

    short_resp = client.post("/api/diagnostics", json={"pid": 4002, "interval_seconds": 0.2})
    short_sid = short_resp.json()["session_id"]
    short_final = wait_session(client, short_sid)
    assert short_final["status"] == "completed"

    mid = client.get(f"/api/diagnostics/{long_sid}").json()
    assert mid["status"] == "waiting_second_sample"

    long_final = wait_session(client, long_sid)
    assert long_final["status"] == "completed"


def test_cancel_waiting_session(client, fakefs: FakeFS):
    fakefs.write_cpu_max("/c/leaf", "max 100000")
    fakefs.stat_defaults("/c/leaf")
    fakefs.write_proc(5001, "/c/leaf", starttime=3)
    sid = client.post("/api/diagnostics", json={"pid": 5001, "interval_seconds": 5}).json()["session_id"]
    cancelled = client.post(f"/api/diagnostics/{sid}/cancel").json()
    assert cancelled["status"] == "cancelled"

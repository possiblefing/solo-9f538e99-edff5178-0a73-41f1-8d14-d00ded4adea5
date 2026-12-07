"""同轮合并调度测试：合并、错峰、取消、单会话中断与分别核对。

场景构造：多个进程分别位于同一祖先组下的不同叶子组，它们的 cgroup 链
共享祖先级与根级。验证：

* 到点相近的会话合在一轮，共同祖先的 cpu.stat 全轮只读一次；
* 到点差距超过额外等待上限的会话分属不同轮（错峰）；
* 轮内取消一个会话：它保持 cancelled，其余会话照常完成；
* 轮内某会话进程退出 / 配额被改：只影响该会话（retest），其余 completed；
* 单会话到点即执行，不空等额外等待上限。
"""

from __future__ import annotations

import time

from tests.conftest import wait_session
from tests.fakefs import FakeFS

BATCH = 0.5  # 测试用额外等待上限


def _setup_shared_tree(fakefs: FakeFS, leaves: list[str], base: str = "/shared"):
    """构造 <base>/<leaf> 叶子组，公共祖先 <base> 与根组都有配额与计数。"""
    fakefs.write_cpu_max("/", "max 100000")
    fakefs.stat_defaults("/")
    fakefs.write_cpu_max(base, "100000 100000")
    fakefs.stat_defaults(base)
    for name in leaves:
        path = f"{base}/{name}"
        fakefs.write_cpu_max(path, "max 100000")
        fakefs.stat_defaults(path)
    for i, name in enumerate(leaves):
        fakefs.write_proc(7001 + i, f"{base}/{name}", starttime=100 + i)
    return {name: 7001 + i for i, name in enumerate(leaves)}


def _rounds(client) -> list[dict]:
    resp = client.get("/api/rounds")
    assert resp.status_code == 200
    return resp.json()


def test_close_due_sessions_merge_into_one_round_and_share_ancestor_reads(
    client_factory, fakefs: FakeFS
):
    pids = _setup_shared_tree(fakefs, ["c1", "c2", "c3"])
    client = client_factory(batch_max_extra_wait_seconds=BATCH)

    created = []
    t0 = time.monotonic()
    for name in ("c1", "c2", "c3"):
        resp = client.post(
            "/api/diagnostics", json={"pid": pids[name], "interval_seconds": 0.4}
        )
        assert resp.status_code == 201, resp.text
        created.append(resp.json()["session_id"])

    finals = [wait_session(client, sid) for sid in created]
    wall = time.monotonic() - t0

    # 全部完成；三个会话合在一轮（最晚到点 ≈ 0.4s+建会话耗时，远小于 3 倍间隔）。
    assert all(f["status"] == "completed" for f in finals)
    assert wall < 1.2, f"三轮串行采样至少需要 1.2s，实际 {wall:.2f}s"

    rounds = _rounds(client)
    assert len(rounds) == 1, f"期望 1 轮，实际 {len(rounds)} 轮: {rounds}"
    rnd = rounds[0]
    assert sorted(rnd["member_session_ids"]) == sorted(created)
    assert rnd["skipped_session_ids"] == []

    # 共同祖先 /shared 与根组 / 全轮只读一次：2 共享级 + 3 私有叶子 = 5 次，
    # 若不合并且各自采样应为 3 × 4 = 12 次。
    assert rnd["shared_level_paths"] == ["/", "/shared"]
    assert rnd["cpu_stat_reads"] == 5, f"cpu.stat 实读次数: {rnd['cpu_stat_reads']}"
    assert rnd["duration_seconds"] >= 0

    # 各会话按自己的首采计算实际间隔：首采时刻不同 -> elapsed 不同，
    # 且都等满了自己的 0.4s 间隔。
    elapsed = [f["report"]["elapsed_seconds"] for f in finals]
    assert all(e >= 0.39 for e in elapsed), elapsed
    assert max(elapsed) - min(elapsed) > 0.005, f"各会话实际间隔应不同: {elapsed}"

    # 每个会话的 sample2 都包含共享祖先级（同一份读数被各自报告引用）。
    for f in finals:
        paths = [lv["path"] for lv in f["sample2"]["levels"]]
        assert paths == [paths[0], "/shared", "/"], paths
        assert f["round_id"] == rnd["round_id"]


def test_staggered_sessions_form_separate_rounds(client_factory, fakefs: FakeFS):
    pids = _setup_shared_tree(fakefs, ["c1", "c2"])
    client = client_factory(batch_max_extra_wait_seconds=0.2)

    s1 = client.post(
        "/api/diagnostics", json={"pid": pids["c1"], "interval_seconds": 0.3}
    ).json()["session_id"]
    # 第二个会话到点比第一个晚 0.7s，超过额外等待上限 0.2s -> 不合轮。
    s2 = client.post(
        "/api/diagnostics", json={"pid": pids["c2"], "interval_seconds": 1.0}
    ).json()["session_id"]

    f1 = wait_session(client, s1)
    assert f1["status"] == "completed"
    # 第一个完成时第二个仍在等待（错峰，未被拖入同一轮）。
    mid = client.get(f"/api/diagnostics/{s2}").json()
    assert mid["status"] == "waiting_second_sample"
    f2 = wait_session(client, s2)
    assert f2["status"] == "completed"

    rounds = _rounds(client)
    assert len(rounds) == 2
    assert all(len(r["member_session_ids"]) == 1 for r in rounds)
    # 各自一轮：没有共享读取，两轮各读 3 级（叶子、/shared、/）。
    assert all(r["cpu_stat_reads"] == 3 for r in rounds)
    assert all(r["shared_level_paths"] == [] for r in rounds)


def test_cancelled_session_stays_cancelled_and_round_continues(
    client_factory, fakefs: FakeFS
):
    pids = _setup_shared_tree(fakefs, ["c1", "c2", "c3"])
    client = client_factory(batch_max_extra_wait_seconds=BATCH)

    sids = [
        client.post(
            "/api/diagnostics", json={"pid": pids[name], "interval_seconds": 0.5}
        ).json()["session_id"]
        for name in ("c1", "c2", "c3")
    ]
    victim, survivors = sids[1], [sids[0], sids[2]]

    cancelled = client.post(f"/api/diagnostics/{victim}/cancel").json()
    assert cancelled["status"] == "cancelled"

    finals = [wait_session(client, sid) for sid in survivors]
    assert all(f["status"] == "completed" for f in finals)

    # 轮次执行完毕后被取消会话仍保持取消，没有被调度器复活。
    after = client.get(f"/api/diagnostics/{victim}").json()
    assert after["status"] == "cancelled"

    rounds = _rounds(client)
    assert len(rounds) == 1
    rnd = rounds[0]
    assert sorted(rnd["member_session_ids"]) == sorted(survivors)
    # 其余两个会话同轮完成：共享 2 级 + 2 私有叶子 = 4 次实读。
    assert rnd["cpu_stat_reads"] == 4
    assert rnd["outcomes"][survivors[0]] == "completed"
    assert rnd["outcomes"][survivors[1]] == "completed"


def test_process_exit_in_round_marks_only_that_session_for_retest(
    client_factory, fakefs: FakeFS
):
    pids = _setup_shared_tree(fakefs, ["c1", "c2"])
    client = client_factory(batch_max_extra_wait_seconds=BATCH)

    s1 = client.post(
        "/api/diagnostics", json={"pid": pids["c1"], "interval_seconds": 0.4}
    ).json()["session_id"]
    s2 = client.post(
        "/api/diagnostics", json={"pid": pids["c2"], "interval_seconds": 0.4}
    ).json()["session_id"]

    # 窗口内 c1 的目标进程退出（proc 目录消失）。
    import shutil

    shutil.rmtree(fakefs.proc_root / str(pids["c1"]))

    f1 = wait_session(client, s1)
    f2 = wait_session(client, s2)
    assert f1["status"] == "retest_required"
    codes = {m["code"] for m in f1["report"]["mismatches"]}
    assert "second_sample_failed" in codes
    assert "重测" in f1["report"]["advice"]
    assert f2["status"] == "completed"

    rounds = _rounds(client)
    assert len(rounds) == 1  # 同轮执行，互不影响
    assert rounds[0]["outcomes"][s1] == "retest_required"
    assert rounds[0]["outcomes"][s2] == "completed"


def test_quota_change_checked_per_session_in_shared_round(
    client_factory, fakefs: FakeFS
):
    pids = _setup_shared_tree(fakefs, ["c1", "c2"])
    client = client_factory(batch_max_extra_wait_seconds=BATCH)

    s1 = client.post(
        "/api/diagnostics", json={"pid": pids["c1"], "interval_seconds": 0.4}
    ).json()["session_id"]
    s2 = client.post(
        "/api/diagnostics", json={"pid": pids["c2"], "interval_seconds": 0.4}
    ).json()["session_id"]

    # 窗口内只有 c1 叶子的配额被调低；共享祖先级不变。
    fakefs.write_cpu_max("/shared/c1", "50000 100000")

    f1 = wait_session(client, s1)
    f2 = wait_session(client, s2)
    # 分别核对：只有 c1 会话检出 quota_changed，c2 会话不受影响。
    assert f1["status"] == "retest_required"
    assert any(
        m["code"] == "quota_changed" and m["level_path"] == "/shared/c1"
        for m in f1["report"]["mismatches"]
    )
    assert f2["status"] == "completed"


def test_single_session_runs_at_its_due_time_without_empty_wait(
    client_factory, fakefs: FakeFS
):
    pids = _setup_shared_tree(fakefs, ["c1"])
    client = client_factory(batch_max_extra_wait_seconds=2.0)

    t0 = time.monotonic()
    sid = client.post(
        "/api/diagnostics", json={"pid": pids["c1"], "interval_seconds": 0.3}
    ).json()["session_id"]
    final = wait_session(client, sid)
    wall = time.monotonic() - t0

    assert final["status"] == "completed"
    # 没有可凑轮的会话：到点（0.3s）即执行，不空等 2.0s 的额外等待上限。
    assert wall < 1.5, f"单会话不应等待额外等待上限，实际 {wall:.2f}s"
    rounds = _rounds(client)
    assert len(rounds) == 1
    assert rounds[0]["cpu_stat_reads"] == 3  # 链上 3 级各读一次

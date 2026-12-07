# 自测记录（交付前核对）

时间：2026-12-07。环境：Debian 12（Python 3.11.2），Linux 7.0.0-44-generic，
cgroup v2（`/sys/fs/cgroup` 类型 `cgroup2`，根 `cpu.max = 200000 100000`，
即 2 核配额）。沙箱内**无 docker/podman 二进制、cgroupfs 以只读挂载、进程无
CAP_SYS_ADMIN、seccomp 禁止 unshare**，因此无法在本沙箱内执行
`docker compose` 或创建真实嵌套 cgroup；按“真实接口采样 + 接口级模拟场景 +
Compose 交付物静态核对”三层完成验证。

本次交付在原有双采样诊断之上新增**第二次采样的同轮合并调度**
（`app/scheduler.py`）：到点相近的会话合在一轮做第二次采样，共同祖先的
`cpu.stat` 全轮只读一次；额外等待上限由 `SAMPLE_BATCH_MAX_EXTRA_WAIT`
配置（默认 2s，Compose 中 3s）。

## 1. 单元/接口测试：30 passed

命令：`python3 -m pytest tests/ -q`

```
30 passed, 1 warning in 5.72s
```

覆盖：

- `tests/test_cgroup_reader.py`（8）：路径规范化与逐级链、`cpu.max` 解析、
  `cpu.stat` 解析、目录 inode 身份、同名重建 inode 变化、`/proc/<pid>/stat`
  starttime 解析、`0::` 缺失与 PID 不存在错误；
- `tests/test_engine.py`（6）：仅祖先组限流的差值与定位、同名重建 inode
  不一致 → retest、配额变化、PID 回收、链深度变化、窗口无限流结论；
- `tests/test_api.py`（10）：`/healthz`、`/docs` 与 OpenAPI、参数校验、
  未知 PID 404、单次预览、HTTP 全链路祖先限流会话、窗口内重建 → retest、
  双会话并发不阻塞、取消会话；
- `tests/test_batch.py`（6，**本次新增**）：
  - 3 个到点相近的会话合在 1 轮，共享祖先 `/shared` 与根组 `/`，
    `cpu.stat` 实读 **5 次**（2 共享级 + 3 私有叶子；未合并需 12 次）；
    各会话实际间隔按各自首采计算（互不相同且均 ≥ 各自间隔）；
  - 错峰（到点差 0.7s > 上限 0.2s）→ 2 轮、每轮 1 会话、无共享读取；
  - 轮内取消 1 个会话 → 保持 `cancelled`（轮次执行后不复活），其余 2 个
    同轮 `completed`（实读 4 次）；
  - 轮内某会话进程退出 → 仅该会话 `retest_required`（`second_sample_failed`），
    其余 `completed`；
  - 轮内某会话叶子配额被改 → 仅该会话检出 `quota_changed`（分别核对），
    其余 `completed`；
  - 单会话到点即执行，不空等额外等待上限（0.3s 间隔在 1.5s 内完成，
    上限设为 2.0s）。

## 2. 样例场景端到端（真实 uvicorn + 模拟 cgroup 文件接口）：34/34

命令：`python3 scripts/fixture_selftest.py --port 8023`
（服务以 `SAMPLE_BATCH_MAX_EXTRA_WAIT=0.8` 启动）
完整输出：`examples/demo-fixture-transcript.txt`（退出码 0）。

关键结果：

- 场景 1（仅祖先组限流）：1.2s 窗口内祖先组 `nr_throttled` 差值 11，
  叶子 0，主限流级正确定位祖先；会话 `completed`。
- 场景 2（同名组重建）：inode `30146677 → 30146698`，配额相同、进程身份
  不变；S1 `retest_required` 且 mismatch 仅含 `group_identity_changed`；
  S2 复测 `completed`。
- 并发：2.5s 长会话等待期间 0.5s 短会话先完成，长会话随后正常完成。
- **场景 3（同轮合并）**：3 个会话（叶子 `w1/w2/w3`，共享祖先
  `/cgdoctor-demo-batch` 与根组）以相同 1.5s 间隔背靠背发起，合在 **1 轮**；
  `shared=['/', '/cgdoctor-demo-batch']`，`cpu.stat` 实读 **5 次**
  （2 共享级 + 3 私有叶子；未合并需 3×4=12 次）；**单轮出报告用时
  0.0027s**；3 个会话各自算出祖先组限流增量（15/15/15，共享同一份读数、
  各自首采基线），实际间隔 1.507/1.505/1.503s（按各自首采计算）。
- **场景 4（错峰）**：1.0s 与 2.6s 间隔的两个会话（到点差 1.6s > 上限
  0.8s）分属 **2 轮**，每轮 1 会话、各读 3 级、无共享；先到点的完成时
  晚到点的仍在等待。
- **场景 5（单会话中断）**：3 个会话同轮，取消其中 1 个 → 取消立即生效、
  轮次执行后仍保持 `cancelled`；其余 2 个同轮 `completed`，实读 **4 次**
  （2 共享级 + 2 私有叶子）。
- 错误路径：不存在 PID → 404；间隔越界 → 422；`/openapi.json` 正常。

## 3. 真实内核采样（非模拟）

以默认根启动服务（`python3 -m uvicorn app.main:app --port 8031`），
`/healthz` 探测 `cgroup2`、控制器齐全；`/docs` 200。

- `python3 scripts/real_sampling_check.py --require-throttle --interval 8 --workers 6`：
  目标 PID 328，链 `['/']`，根 `cpu.max=200000 100000`（2 核）；8s 窗口
  根级 `nr_throttled` 差值 **80**、`nr_periods` +80、占比 1.0、
  `throttled_usec` +32,231,394；会话 `completed`；并发短会话在主会话等待
  期间完成。报告存档 `examples/runtime/real-sampling-report.json`。
- **真实环境同轮合并自检**：启动 2 个真实忙等进程（各 2 worker，链同为
  `['/']`），背靠背发起 2 个 4s 诊断（服务默认
  `SAMPLE_BATCH_MAX_EXTRA_WAIT=2`）：
  - 2 个会话合在 **1 轮**，`shared=['/']`，根组 `cpu.stat` 实读 **1 次**
    （未合并需 2 次）；
  - 两个会话均 `completed`，限流增量一致（+40），实际间隔
    **4.003s / 4.001s**（各按各自首采计算）；
  - **单轮出报告用时 0.0014s**，端到端墙钟 4.04s（≈ 间隔本身）。

## 4. 交付物静态核对

- `python3 -m compileall app demo scripts tests`：通过；
- `bash -n scripts/host_demo.sh scripts/cleanup_demo_cgroups.sh`：通过；
- `docker-compose.yml`：PyYAML 解析通过；`cgroup-doctor` 服务含
  `SAMPLE_BATCH_MAX_EXTRA_WAIT: "3"` 环境变量、只读挂载、`cgroupns: host`、
  健康检查；`demo-lab`（`profiles: ["demo"]`、privileged、`pid: host`、
  rw cgroup 挂载）；
- `demo/lab_scenario.py --help`：正常；三个场景（仅祖先组限流 / 同名组重建 /
  多容器同轮合并）的断言与 API 契约和 `scripts/fixture_selftest.py` 同构。

## 5. 尚未在本沙箱执行的验收

- 真实 Docker Engine 上的 `docker compose up --build` 与
  `docker compose --profile demo run --rm demo-lab`（沙箱无 Docker 运行时）。
  代码路径已被第 2/3 节等价覆盖；在目标 Linux+cgroup v2 宿主上按 README
  第 2/3 节执行即可做最终验收（预期三个场景全部 PASS）。

# 自测记录（交付前核对）

时间：2026-12-06。环境：Debian 12（Python 3.11.2），Linux 7.0.0-44-generic，
cgroup v2（`/sys/fs/cgroup` 类型 `cgroup2`，根 `cpu.max = 200000 100000`，
即 2 核配额；12 核亲和性）。沙箱内**无 docker/podman 二进制、cgroupfs 以只读
挂载、进程无 CAP_SYS_ADMIN、seccomp 禁止 unshare**，因此无法在本沙箱内执行
`docker compose` 或创建真实嵌套 cgroup；按“真实接口采样 + 接口级模拟场景 +
Compose 交付物静态核对”三层完成验证。

## 1. 单元/接口测试：24 passed

命令：`PYTHONPATH=<fastapi/uvicorn/httpx/pytest 安装目录> python3 -m pytest tests/ -q`

```
24 passed, 1 warning in 2.16s
```

覆盖：

- `tests/test_cgroup_reader.py`（8）：路径规范化与逐级链、`cpu.max` 解析
  （max / 核数折算 / 缺文件）、`cpu.stat` 解析、目录 inode 身份、同名重建
  inode 变化、`/proc/<pid>/stat` starttime 解析、`0::` 缺失与 PID 不存在错误；
- `tests/test_engine.py`（6）：仅祖先组限流的差值与定位、同名重建 inode
  不一致 → retest、配额变化、PID 回收（starttime 变化）、链深度变化、
  窗口无限流结论；
- `tests/test_api.py`（10）：`/healthz`（含 cgroup2 类型探测）、`/docs` 与
  OpenAPI、根路径重定向、参数校验 422、未知 PID 404、单次预览接口、
  HTTP 全链路祖先限流会话、等待窗口内重建 → retest、双会话并发不阻塞、
  取消会话。

## 2. 样例场景端到端（真实 uvicorn + 模拟 cgroup 文件接口）：20/20

命令：`python3 scripts/fixture_selftest.py --port 8013`
完整输出：`examples/demo-fixture-transcript.txt`（退出码 0）。

关键结果：

- 场景 1（仅祖先组限流）：1.2s 窗口内
  `/cgdoctor-demo-ancestor`（配额 `100000 100000`=1 核）`nr_throttled`
  差值 11，叶子 `.../worker`（`max`）差值 0，主限流级正确定位祖先，
  整组口径说明存在；会话 `completed`。
- 场景 2（同名组重建）：旧 app inode `29255558` → 同名重建后
  `29255569`，配额同为 `100000 100000`、同一 PID/starttime；
  S1 状态 `retest_required`，mismatch 仅含
  `group_identity_changed`（expected ino=旧，actual ino=新）；
  S2 复测 `completed`，新 app 窗口限流 9 次，报告 inode 为新值。
- 并发：2.5s 长会话等待 0.6s 后发起 0.5s 短会话，短会话先
  `completed`，此时长会话仍 `waiting_second_sample`，随后正常完成。
- 错误路径：不存在 PID → 404 `process_not_found`；间隔 0.01s（低于
  `SAMPLE_MIN_INTERVAL=0.2`）→ 422；`/openapi.json` 标题为
  `cgroup-doctor · cgroup v2 CPU 限流诊断`。

## 3. 真实内核采样（非模拟）

先以默认根启动服务：

```
PYTHONPATH=/tmp/pylibs python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000
GET /healthz → cgroup_v2_root_detected=true, cgroup2_magic=true,
              cgroup_controllers="cpuset cpu io memory hugetlb pids rdma misc dmem"
GET /docs   → 200，页面含 Swagger UI；/openapi.json 正常
```

再执行 `python3 scripts/real_sampling_check.py --require-throttle --interval 8 --workers 6`
（脚本自行启动 `demo/burn_cpu.py --workers 6` 真实忙等负载并以其父进程真实
PID 发起诊断）。结果（存档 `examples/sample-report-real.json`）：

- 目标 PID 444，cgroup 链 `['/']`，根目录 inode 787110，
  `cpu.max=200000 100000`（2.0 核）；
- 样本 1 `nr_throttled=84`，样本 2 `nr_throttled=164` → **窗口新增 80 次**；
  `nr_periods` 差值 80，`throttled_period_ratio=1.0`，
  `throttled_usec` 差值 32,166,973；
- 会话 `completed`，结论正确生成中文逐级报告；
- 并发短会话（sleeper PID，2s 间隔）在主会话 8s 等待期间完成，主会话当时
  仍为 `waiting_second_sample`；
- 在此之前的手工探针也确认：5 个忙等进程运行 6s 后，宿主根 `cpu.stat`
  `nr_throttled` 由 0 增至 64、`throttled_usec` 增至 18,616,391，
  证明本环境内核限流计数真实可观测、本工具读取路径正确。

## 4. 交付物静态核对

- `python3 -m compileall app demo scripts tests`：通过；
- `bash -n scripts/host_demo.sh scripts/cleanup_demo_cgroups.sh`：通过；
- `docker-compose.yml`：PyYAML 解析通过，含 `cgroup-doctor`（端口 8000、
  只读挂载 `/sys/fs/cgroup:/host/sys/fs/cgroup:ro`、`/proc:/host/proc:ro`、
  `cgroupns: host`、healthcheck）与 `demo-lab`（`profiles: ["demo"]`、
  `privileged`、`pid: host`、`cgroupns: host`、rw cgroup 挂载、
  `depends_on: cgroup-doctor (service_healthy)`）；
- `demo/lab_scenario.py --help`：正常；其断言与 API 契约和
  `scripts/fixture_selftest.py` 完全同构。

## 5. 尚未在本沙箱执行的验收

- 真实 Docker Engine 上的 `docker compose up --build` 与
  `docker compose --profile demo run --rm demo-lab`（沙箱无 Docker 运行时）。
  代码路径已被第 2/3 节等价覆盖；在目标 Linux+cgroup v2 宿主上按 README
  第 2/3 节执行即可做最终验收。

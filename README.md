# cgroup-doctor · Linux cgroup v2 CPU 限流逐级诊断

容器响应变慢时，值班员需要回答一个问题：**目标进程所在 cgroup 链上，到底是哪一级
的 CPU 配额触发了内核限流？**

本项目用 FastAPI 实现一个 cgroup v2 只读诊断服务：在 Swagger UI（`/docs`）中填入
**宿主 PID** 和**采样间隔**发起实测，服务立即采集第 1 次样本，等待间隔后自动采集
第 2 次样本，沿进程所在组**自叶子向根逐级**返回内核提供的：

- `cpu.max` 配额（并折算为等效 CPU 核数）；
- `cpu.stat.nr_throttled` 等计数的**窗口新增差值**（新增限流次数、限流周期占比、
  被限流时长增量）；
- 每一级的组身份 `(path, st_dev, st_ino)`。

并对两次采样做一致性校验：进程身份（PID + `starttime`）、进程所属组、链上**每一级**
组的身份（inode）与配额（`cpu.max` 原始指纹）任一对不上，就返回
`retest_required` 与逐条 mismatch，明确提示**重测**。

同时诊断多个容器时，第二次采样按**同轮合并**调度：各会话从首采完成起算等满
自己的间隔才到点，到点相近（差距 ≤ `SAMPLE_BATCH_MAX_EXTRA_WAIT`，默认 2s）
的会话合在**同一轮**；轮内共同祖先的 `cpu.stat` **只读一次**（须等使用这份
读数的会话全都到点后才读），每个会话仍各自核对进程身份、组路径、各级组身份
与配额，并按自己的首采计算限流增量与实际间隔。已取消的会话保持取消，不影响
同轮其余诊断。

> 口径提醒：cgroup v2 的 `cpu.stat` 由内核按 cgroup 层级递归维护，**祖先组的
> `nr_throttled` 是整组统计**——包含该组下所有子组与全部进程，不只目标 PID。
> 报告中每一级都带 `count_scope=cgroup_whole_group` 与中文说明。

---

## 1. 工作流程

```
值班员在 /docs 填 pid + interval_seconds
        │
        ▼
POST /api/diagnostics
   ├─ 立即采样 #1：/proc/<宿主pid>/{stat,cgroup} + 逐级 cpu.max/cpu.stat + 目录 inode
   └─ 向调度器登记到点时刻 due = 首采完成时刻 + interval
        │
        │  等待期间事件循环照常服务其他请求（可并发发起任意多个诊断）
        ▼
   调度器组轮：到点相近（差距 ≤ SAMPLE_BATCH_MAX_EXTRA_WAIT）的会话合为一轮，
   执行时刻 = 轮内最晚到点（共同祖先读数须等所有使用者到点）
        │
        ▼
   采样 #2（一轮一次）：各会话分别读 /proc 身份与组路径；
   共同祖先级全轮只读一次 cpu.stat，私有级各自读取
        │
        ▼
   逐会话一致性比对（进程 / 所属组 / 每级身份 inode / 每级配额 / 链深度 / 计数单调性），
   各会话按自己的首采计算限流增量与实际间隔
        │
        ├─ 全部一致 → status=completed：逐级差值 + 限流定位 + 处置建议
        └─ 任一不一致 → status=retest_required：mismatches 明细 + 重测建议
```

轮询 `GET /api/diagnostics/{session_id}` 即可拿到进度与报告；`GET /api/diagnostics`
列出最近会话；`POST /api/diagnostics/{id}/cancel` 可取消等待中的会话（已取消的
会话保持取消，同轮其余诊断照常完成）；`GET /api/rounds` 查看每轮的成员会话、
共享祖先级与 `cpu.stat` 实际读取次数。

另有只读预览接口 `GET /api/pids/{pid}/cgroup-tree`，发起双采样前可先确认 PID 归属
与当前配额/计数。

---

## 2. 快速开始（Docker Compose）

要求宿主机使用 **cgroup v2 统一层级**：

```bash
stat -fc %T /sys/fs/cgroup        # 输出 cgroup2fs
```

> cgroup v1/混合层级不在支持范围：接口只认 `/proc/<pid>/cgroup` 中的 `0::` 条目，
> 缺失时返回 409 `cgroup_v2_missing`。

启动服务：

```bash
docker compose up --build -d cgroup-doctor
docker compose ps
curl -s http://localhost:8000/healthz | python3 -m json.tool
```

打开 **http://localhost:8000/docs**：

1. 先在宿主机确认目标进程的**宿主 PID**，例如：
   ```bash
   ps -ef | grep <容器内进程名>
   cat /proc/<PID>/cgroup        # 应看到 0::/... 形式的 cgroup v2 路径
   ```
2. 在 `POST /api/diagnostics` 的 “Try it out” 中填入：
   ```json
   { "pid": 12345, "interval_seconds": 8.0, "note": "订单容器变慢" }
   ```
   （`interval_seconds` 建议 5~15 秒；服务端默认允许 1~300 秒，可用环境变量调整。）
3. Execute 后拿到 `session_id`，用 `GET /api/diagnostics/{session_id}` 轮询
   （在 /docs 里直接 Execute 即可），直到 `status` 变为：
   - `completed`：查看 `report.levels`（叶子在前）与 `report.summary`；
   - `retest_required`：按 `report.mismatches[].message` 核对变化后重新发起会话。

部署拓扑（见 `docker-compose.yml`）：

- `cgroup-doctor` 服务以非 root 用户运行，`cgroupns: host`，并只读挂载
  宿主 `/sys/fs/cgroup → /host/sys/fs/cgroup` 与宿主 `/proc → /host/proc`，
  通过 `CGROUP_ROOT` / `PROC_ROOT` 指向挂载点——因此 /docs 里填的就是**宿主 PID**，
  读到的 cgroup 路径与宿主 cgroup 根一一对应；
- 端口映射 `8000:8000`，带 `/healthz` 健康检查。

停止：`docker compose down`。

---

## 3. 样例演示（两个规定场景）

一键运行内置演示（特权 `demo-lab` 容器会在宿主 cgroup v2 上**真实创建层级、
制造限流、重建同名组**，并通过 compose 网络调用 API 自动断言）：

```bash
docker compose up --build -d cgroup-doctor      # 若已启动可省略
docker compose --profile demo run --rm demo-lab
```

演示结束自动清理 `cgdoctor-demo-*` cgroup；退出码 0 表示全部断言通过。

### 场景 A：仅祖先组限流

```
/sys/fs/cgroup/cgdoctor-demo-ancestor/            cpu.max = 100000 100000  (1 核)
/sys/fs/cgroup/cgdoctor-demo-ancestor/worker/     cpu.max = max 100000      (不限额)
        └─ demo/burn_cpu.py --workers 4 运行在 worker 组
```

4 个忙等进程的需求超过祖先组 1 核配额，而叶子组没有配额。预期 API 报告：

- 会话 `completed`，两次采样身份/配额全部一致；
- `worker`（depth=0，进程所在组）`throttle_count = 0`；
- `cgdoctor-demo-ancestor`（depth=1，祖先组）`throttle_count > 0`，
  `primary_level` 指向祖先；
- 报告明确写出“限流由祖先组配额触发，祖先计数为整组口径”；
- 演示脚本还会直接读内核 `cpu.stat` 做交叉验证（祖先 `nr_throttled` 真实增长）。

这正是值班场景的核心结论：**只看容器自身 cgroup 会漏掉祖先/上层 slice 的配额。**

### 场景 B：同名组重建

```
cgdoctor-demo-rebuild/app/   第一次：inode=X，cpu.max=100000 100000，目标进程 P 在内
```

第一个诊断会话（间隔 8s）的两次采样之间，演示脚本执行：

1. 把进程树迁移到临时组 `hold`；
2. 删除旧 `app`；
3. 用**相同名字**重建 `app`（新 inode=Y），写回**完全相同**的 `cpu.max`；
4. 把**同一个进程**（PID 与 starttime 均不变）移回新 `app`。

预期：

- S1 返回 `status=retest_required`，mismatches 含
  `group_identity_changed`：`(path=/cgdoctor-demo-rebuild/app, ino X → Y)`；
- **不**报 `process_identity_changed`、**不**报 `quota_changed`——证明 inode
  身份校验能识破“同名组重建”这一路径名陷阱；
- 随后对重建后的新组发起 S2 复测（间隔 4s），得到 `completed` 且新 app 级
  `throttle_count > 0`，即“按提示重测后拿到有效诊断”。

### 场景 C：多容器同轮合并

```
cgdoctor-demo-batch/            cpu.max = 200000 100000  (2 核)
cgdoctor-demo-batch/w1..w3/     cpu.max = max 100000，各跑 2 个忙等 worker
```

对 3 个烧负载进程**同时**发起诊断（相同间隔、到点相近），并立即取消其中 1 个。
预期：

- 其余 2 个会话合在**同一轮**完成第二次采样，`GET /api/rounds` 可见该轮
  成员恰为 2 个幸存会话；
- 共同祖先 `cgdoctor-demo-batch` 与根组的 `cpu.stat` 全轮**只读一次**：
  `cpu_stat_reads = 2 共享级 + 2 私有叶子 = 4`（未合并需 6 次）；
- 被取消的会话保持 `cancelled`（轮次执行后也不复活）；
- 每个会话按自己的首采基线算出祖先组限流增量 > 0（6 核需求 > 2 核配额），
  实际间隔各自独立。

> 裸机（root + cgroup v2、已装依赖）也可运行等价脚本：
> `sudo bash scripts/host_demo.sh`（自动起本地 uvicorn 并运行 `demo/lab_scenario.py`）；
> 遗留组可用 `sudo bash scripts/cleanup_demo_cgroups.sh` 清理。

---

## 4. 不依赖 Docker 的自测

本仓库自带三层自动化验证（开发/CI 可用）：

```bash
make install          # 或 pip install -r requirements-dev.txt
make test             # 30 个 pytest：读取解析、比对引擎、API 路由/并发/重建、同轮合并
make demo-fixture     # 临时假 cgroup/proc + 真实 uvicorn，HTTP 跑通全部场景（34 项断言）
make real-check       # 对已在 8000 运行的服务做真实内核采样（启动 6 worker 烧负载）
```

- `scripts/fixture_selftest.py` 用临时目录模拟 cgroup v2 文件接口与 `/proc`，
  后台线程模拟内核推进 `cpu.stat`，并真实执行同名重建，然后启动真实 uvicorn、
  经 HTTP 验证两个场景、并发、同轮合并（公共祖先实读次数）、错峰与轮内取消；
  完整输出见 `examples/demo-fixture-transcript.txt`。
- `scripts/real_sampling_check.py` 启动真实 `demo/burn_cpu.py`，对真实宿主 PID
  发起诊断。本仓库交付环境中的实测结果（根组 `cpu.max=200000/100000` 即 2 核、
  6 个忙等 worker）：8 秒窗口内根级 `nr_throttled` 差值 **80**、
  `nr_periods` 差值 80、限流周期占比 1.0，报告存档于
  `examples/sample-report-real.json`。

---

## 5. API 速览

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/docs` | Swagger UI（主要操作入口） |
| `GET` | `/openapi.json` | OpenAPI 描述 |
| `GET` | `/healthz` | 健康检查 + cgroup v2 根探测（控制器/文件系统类型） |
| `GET` | `/api/pids/{pid}/cgroup-tree` | 单次预览链上各级配额与当前计数 |
| `POST` | `/api/diagnostics` | 创建双采样会话 `{pid, interval_seconds, note?}`，返回 201 与样本 1 |
| `GET` | `/api/diagnostics` | 最近会话列表 |
| `GET` | `/api/diagnostics/{id}` | 会话状态 + 样本 1/2 + 报告 |
| `POST` | `/api/diagnostics/{id}/cancel` | 取消等待中的会话（保持取消，不影响同轮其余会话） |
| `GET` | `/api/rounds` | 最近的第二次采样轮次：成员、共享祖先级、`cpu.stat` 实读次数、出报告用时 |

会话状态机：`waiting_second_sample → completed | retest_required | failed | cancelled`。

`report.mismatches[].code` 取值：

| code | 含义 |
|---|---|
| `process_identity_changed` | 两次采样 PID 相同但 `starttime` 不同（PID 回收/进程重建） |
| `process_identity_unreadable` | 无法解析 starttime，身份无法确认 |
| `second_sample_failed` | 第 2 次采样时 PID/cgroup 已不可读（进程窗口内消失） |
| `hierarchy_depth_changed` | cgroup 链级数变化（进程被迁移/层级重建） |
| `group_path_changed` | 同深度级别的路径发生变化 |
| `group_identity_changed` | 某级 `(dev, ino)` 变化（**同名组重建**的核心信号） |
| `group_identity_unreadable` | 组目录 stat 失败 |
| `quota_changed` | 某级 `cpu.max` 原始内容变化 |
| `counter_regression` | 同一身份下计数差值为负（数据异常/重建） |

`report.levels[]` 为叶子→根顺序，关键字段：`depth`、`role`
（`process_group`/`ancestor`/`root`）、`path`、`dev/ino`、`quota`
（`raw/quota_us/period_us/effective_cpus/unlimited`）、
`counters_first/second`、`delta`、`throttle_count`（= `delta.nr_throttled`，
即新增限流次数）、`throttled_period_ratio`、`throttled_in_window`、
`count_scope`、`accounting_note`。

---

## 6. 配置项（环境变量）

| 变量 | 默认 | 说明 |
|---|---|---|
| `CGROUP_ROOT` | `/sys/fs/cgroup` | cgroup v2 根目录；Compose 中为 `/host/sys/fs/cgroup` |
| `PROC_ROOT` | `/proc` | proc 根目录；Compose 中为 `/host/proc` |
| `SAMPLE_MIN_INTERVAL` | `1` | 允许的最小采样间隔（秒） |
| `SAMPLE_MAX_INTERVAL` | `300` | 允许的最大采样间隔（秒） |
| `SAMPLE_BATCH_MAX_EXTRA_WAIT` | `2` | 同轮合并的额外等待上限（秒）：到点差距不超过该值的会话合在一轮，共同祖先 `cpu.stat` 只读一次；`0` 表示不合并 |
| `SESSION_TTL_SECONDS` | `1800` | 已结束会话在内存中的保留时间 |
| `MAX_SESSIONS` | `64` | 同时保留的会话上限 |

服务无状态（会话保存在进程内存），重启后会话清空；诊断本身只读宿主文件系统，
不修改任何 cgroup。

---

## 7. 目录结构

```
.
├── app/                    # FastAPI 服务
│   ├── main.py             # 路由、/docs、应用工厂
│   ├── config.py           # 环境变量配置
│   ├── schemas.py          # Pydantic 模型（OpenAPI 来源）
│   ├── cgroup.py           # cgroup v2 读取：链/身份 inode/cpu.max/cpu.stat + 实读计数
│   ├── procfs.py           # /proc/<pid> 身份与 0:: cgroup 路径
│   ├── sampler.py          # 单次完整采样 / 轮次样本组装
│   ├── scheduler.py        # 第二次采样的同轮合并调度器（共同祖先只读一次）
│   ├── engine.py           # 双采样比对、mismatch、限流定位与中文结论
│   └── sessions.py         # 会话管理器（登记到点、TTL、取消）
├── demo/
│   ├── burn_cpu.py         # 标准库 CPU 忙等负载（可自移入指定 cgroup）
│   └── lab_scenario.py     # Docker/裸机样例演示编排与断言（三个场景）
├── scripts/
│   ├── host_demo.sh              # 裸机 root 一键演示
│   ├── cleanup_demo_cgroups.sh    # 清理 cgdoctor-demo-* 组
│   ├── fixture_selftest.py       # 假 cgroup 端到端自测（34 项断言）
│   └── real_sampling_check.py    # 真实内核采样自检
├── tests/                  # pytest 套件（30 项）
├── examples/               # 真实报告样例与演示记录
├── docs/SELFTEST.md        # 自测记录（已验证证据）
├── Dockerfile
├── docker-compose.yml      # cgroup-doctor + profile=demo 的 demo-lab
├── requirements.txt / requirements-dev.txt
└── Makefile
```

---

## 8. 实现状态与验证说明

### 已实现

- FastAPI 服务与中文 Swagger `/docs`（含字段说明、默认间隔、示例）、`/redoc`、
  `/openapi.json`、`/healthz`；
- 按宿主 PID（`PROC_ROOT` 可指向宿主 proc 挂载）解析进程身份与 cgroup v2 路径，
  沿链叶子→根逐级读取 `cpu.max` 配额（含核数折算）与 `cpu.stat`
  （`nr_throttled`/`nr_periods`/`throttled_usec` 等差值），并附带
  `cpu.stat.local`（若内核提供）；
- 双采样异步会话：创建即取样本 1，后台间隔后取样本 2；会话互相独立、文件 IO
  走线程池，等待期间可并发发起其他诊断；支持列表、轮询、取消、TTL 清理；
- **第二次采样的同轮合并调度**（`app/scheduler.py`）：各会话从首采完成起算等满
  自己的间隔到点；到点相近（差距 ≤ `SAMPLE_BATCH_MAX_EXTRA_WAIT`）的会话合在
  一轮，执行时刻为轮内最晚到点；轮内共同祖先的 `cpu.stat` 只读一次（被 ≥2 个
  会话引用的级），私有级各自读取；每个会话仍各自读 `/proc` 核对进程身份与组
  路径、分别核对各级组身份与配额，并按自己的首采计算限流增量与实际间隔；
  没有可凑轮的会话到点即执行，不空等额外等待上限；`GET /api/rounds` 暴露每轮
  成员、共享级、`cpu.stat` 实读次数与出报告用时；
- 五类一致性校验（进程身份、所属组、每级路径/inode 身份、每级配额、链深度/计数
  单调性），任一不符返回 `retest_required` 与结构化 mismatch 和重测建议；
  第二次采样时进程已退出同样按会话粒度提示重测，不影响同轮其他会话；
  已取消的会话保持取消，同轮其余诊断继续运行；
- 限流定位结论：标出所有窗口内新增限流的级别、主限流级（限流次数最多），并对
  “仅祖先组限流”给出专门的中文解释；每一级标注整组统计口径；
- Docker Compose：`cgroup-doctor`（非 root、宿主 cgroup/proc 只读挂载、
  `cgroupns: host`、健康检查）与 `demo-lab`（`--profile demo`，特权、宿主 PID、
  rw cgroup 挂载）两个服务；
- 三个样例演示的完整自动化：仅祖先组限流（含内核原始计数交叉验证）、同名组重建
  （同路径同配额、inode X→Y、进程身份不变，S1 提示重测 + S2 复测成功）、
  多容器同轮合并（3 会话同时诊断、取消 1 个，其余 2 个同轮完成、共同祖先
  `cpu.stat` 实读 4 次）；
- 测试与自测：30 个 pytest 用例、fixture 端到端 34 项断言、真实内核采样自检、
  真实环境同轮合并自检、shell/YAML/Python 语法校验。

### 已验证（在交付沙箱内真实执行）

- `pytest tests/`：**30 passed**；
- `scripts/fixture_selftest.py`（真实 uvicorn + HTTP + 模拟 cgroup 接口）：
  **34/34 通过**，输出见 `examples/demo-fixture-transcript.txt`。其中同轮合并
  场景：3 个会话（共享祖先 `/cgdoctor-demo-batch` 与根组）合在 1 轮，
  `cpu.stat` 实读 **5 次**（2 共享级 + 3 私有叶子；未合并需 12 次），单轮
  出报告用时约 3ms；错峰场景（到点差 1.6s > 上限 0.8s）产生 2 轮、各读 3 级；
  轮内取消场景：取消 1 个会话后其余 2 个同轮完成（实读 4 次），被取消会话
  保持 `cancelled`；
- `scripts/real_sampling_check.py --require-throttle` 对本机真实 cgroup v2 根
  （`cpu.max=200000 100000`）运行 6 个忙等 worker：8 秒窗口根级
  `nr_throttled` 真实增长 **80**、`nr_periods` +80、占比 1.0，会话
  `completed`，并发短会话在主会话等待期间正常完成；报告见
  `examples/sample-report-real.json`；
- 真实环境同轮合并自检：对 2 个真实忙等进程（链同为 `['/']`）同时发起 4s
  诊断，合在 1 轮，根组 `cpu.stat` 实读 **1 次**（未合并需 2 次），两个会话
  各自实际间隔 4.003s/4.001s（按各自首采计算），限流增量一致（+40），
  单轮出报告约 1.4ms；
- `docker-compose.yml` 通过 YAML 解析与服务/配置核对；shell 脚本通过 `bash -n`；
  全部 Python 通过 `compileall`；
- 本沙箱**没有 Docker 运行时、cgroupfs 只读且无 CAP_SYS_ADMIN、seccomp 禁止
  unshare**，因此未能在此实际执行 `docker compose` 与在真实宿主 cgroup 上跑
  `demo-lab`；该路径的等价逻辑已由 fixture 端到端测试（同一套 API 契约与场景
  断言）和真实根组采样/真实同轮合并覆盖，`demo/lab_scenario.py` 仅使用标准库
  且通过 `--help`/编译检查。

### 待补 / 建议后续

- 在具备 Docker + cgroup v2 的真实 Linux 宿主上执行
  `docker compose up --build -d cgroup-doctor && docker compose --profile demo run --rm demo-lab`
  做一次最终验收（预期两个场景全部 PASS；不同内核版本 `cpu.stat` 字段可能有
  差异，解析已按缺失键容错）；
- 多实例/持久化：当前会话存内存，重启丢失；如需审计可加 SQLite/Redis 与报告
  留存（`examples/runtime/` 已是落盘示例的雏形）；
- 可补充 Prometheus 指标端点（各级 throttle delta）与 WebSocket 推送；
- 若目标环境是 Docker Desktop（VM 内 cgroup）或 rootless Docker，宿主路径挂载
  语义可能不同，需按实际 cgroup 根调整 `CGROUP_ROOT/PROC_ROOT`。

---

## 9. 常见问题

**Q：返回 409 `cgroup_v2_missing`？**
A：目标 PID 的 `/proc/<pid>/cgroup` 没有 `0::` 行，说明宿主是 cgroup v1/混合
层级，或 `PROC_ROOT` 挂载指向了容器自身 proc 而非宿主 proc。确认 compose 的
`/proc:/host/proc:ro` 与 `PROC_ROOT=/host/proc`。

**Q：会话一直 `waiting_second_sample`？**
A：正常——第二次采样在 `interval_seconds` 后执行；请按间隔 + 数秒超时轮询。
服务重启会丢失内存会话（404），重新发起即可。

**Q：报告说 `retest_required` 但我没动过 cgroup？**
A：查看 `mismatches`：若为 `process_identity_changed`，通常是目标容器/PID 在
窗口内重启（PID 复用）；若为 `group_identity_changed`，是 cgroup 被重建
（常见于容器 restart 复用同名 cgroup 路径）；若为 `quota_changed`，是
cpu.max 在窗口内被调整。请在负载与容器稳定后重新发起会话。

**Q：为什么祖先组限流次数看起来比目标进程的负载“大”？**
A：祖先 `cpu.stat` 是整组递归口径，包含该组内所有容器/进程的贡献；这正是
“沿组向上逐级定位”的意义——限流配额设在某一级时，计数也累积在那一级。

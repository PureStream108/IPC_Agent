# IPC_CTFAgent CTF 模式：代码与工具链梳理

> 调研日期：2026-12-09
> 范围：CTF/比赛模式；Pentest 仅在边界处提及。
> 说明：以当前工作区代码为准。`docs/ctf-mode.md` 的设计描述略有滞后，实际实现拆分更细。

---

## 一、结论先行

CTF 模式只有**一条执行路径**：`CompetitionRun`。

- **远程比赛**：`Workflow → Preflight → Start` 创建 run，平台同步题目。
- **本地单题**：普通 Project 第一次 `Start` 时被 adopt 成 **one-challenge local run**，与远程 run 共用同一套调度、席位、提交台账和停止/恢复语义。
- **判题权威**：远程以平台 verdict 为准；本地以 goal 边 + `verify_flag` / `accept_verified_flag` 为准。
- **解出 flag 与生成 WP/记忆是两条路**：WP 或后处理失败不会回滚已确认的解题结果。
- **Diamond 在 CTF 里是题内角色**（补 Intent、生成 WP）；派席由 `CompetitionService` 负责。LLM 规划器（`diamond_planner.py`）目前只用于 Pentest。

```
Web UI / REST / IPC Chat / Ops tools
        │  Workflow preflight/start 或 POST /projects/{id}/start
        ▼
CompetitionService（唯一调度循环，1s tick）
  ├─ CompetitionStore (PostgreSQL：run/challenge/session/assignment/submission/...)
  ├─ CompetitionPlatform（远程） / LocalPlatform（本地）
  ├─ Orchestrator → Diamond / Member / Sandbox
  ├─ 实例生命周期 / 提交判题 / WP 后处理 / 观察指标
  └─ ZMQ PUB/SUB + gRPC over UDS + PostgreSQL 持久邮箱
```

---

## 二、代码地图

| 层 | 目录 | 关键文件 | 职责 |
|---|---|---|---|
| 控制 API | `backend/api/` | `competition.py`、`solve.py`、`project.py`、`project_ownership.py`、`ops_agent.py` | preflight/start、run 控制、Project 生命周期、IPC 会话 |
| 比赛调度 | `backend/competition/` | `service.py`、`policy.py`、`store.py`、`platform.py`、`local.py`、`watcher.py` | run 主循环、纯策略、持久化门面、平台/本地适配视图、自动开赛 |
| 调度分项 | `backend/competition/services/` | `runs.py`、`scheduling.py`、`submissions.py`、`instances.py`、`lifecycle.py`、`recovery.py`、`artifacts.py`、`planning.py`、`instance_cleanup.py` | Start/控制、派席、提交、实例、结束、恢复、WP/park digest、计划事件 |
| 持久化 | `backend/competition/repositories/` | `runs.py`、`assignments.py`、`sessions.py`、`submissions.py`、`plans.py`、`messages.py`、`views.py`、`writeups.py` | 只做短事务；advisory lock 按 run 分片 |
| 协作传输 | `backend/competition/` | `transport.py`、`collaboration.py`、`workspace.py`、`schema.py`、`conversation.py`、`runtime.py` | gRPC Pair、ZeroMQ 广播、共享产物、表结构、模型会话适配 |
| Harness | `backend/core/`、`backend/core/orchestration/` | `orchestrator.py`、`diamond.py`、`ipc.py`、`curator.py`；`dispatch.py`、`members.py`、`projects.py`、`completion.py`、`parking.py` | Project 调度、Diamond、flag 事务、Sugilite、成员启动/回收 |
| Member | `backend/members/`、`backend/members/execution/` | `base_member.py`、`member_tools.py`、`facts.py`；`native.py`、`dispatch.py`、`context.py`、`environment.py`、`jobs.py`、`graph_actions.py`、`legacy.py` | 工具面、原生 turn 循环、动作分发、上下文注入、后台作业 |
| Agent 运行时 | `backend/agent/` | `runtime.py`、`session.py`、`compaction.py`、`jobs.py`、`job_service.py`、`job_digest.py`、`watchdog.py` | 事件溯源会话、压缩、恢复、作业与摘要 |
| 沙箱 | `backend/sandbox/` | `container_pool.py`、`task_sandbox.py`、`sandbox.py`、`guard.py`、`network_manager.py`、`output.py`、`webui_proxy.py`、`resource_limiter.py` | 每题容器 / 本地沙箱、命令守卫、输出预算、WebUI 代理 |
| 工具注册 | `backend/tools/` | `registry/*.yaml`、`tool_registry.py`、`catalog.yaml`、`catalog.py`、`catalog_docs/`、`member_tools.txt`、`tool_mcp.py` | 按分类暴露工具、可检索目录、成员清单、MCP |
| MCP / 技能 / 记忆 | `backend/mcp/`、`backend/skills/`、`backend/memory/` | `mcp_server.py`、`mcp_client.py`；`store.py`、`mcp.py`；`memory_mcp.py`、`memory_store.py`、`recall.py` | 进程内 MCP、技能包、记忆检索 |
| 平台接入 | `backend/platform/` | `adapter.py`、`mapping.py`、`factory.py`、`presets.py`、`downloads.py`、`verdict.py`；`gzctf/`、`tsecbench/`、`ret2shell/`、`ichunqiu/`、`nestctf/` | 平台认证/题目/附件/实例/判题、Workflow 预设、操作员 CLI |
| Ops / Workflow | `backend/ops/` | `service.py`、`store.py`、`models.py`、`tools.py`、`ipc_mcp.py`、`questions.py`、`attachments.py` | Workflow/secret、导入、IPC 工具 |
| 前端 | `frontend/` | `js/projects.js`、`js/ctf-graph.js`、`js/app.js`、`index.html`、`pentest.js` | Runs 弹窗、Project 工作面、图谱 |
| 镜像与部署 | `docker/member/Dockerfile`、`Dockerfile`、`docker-compose.yml`、`docker-compose.e2e.yml` | 任务镜像、应用镜像、编排 |
| 脚本 / CI | `scripts/`、`.github/workflows/ci.yml` | 工具链同步检查、E2E、监控、打包校验 |

---

## 三、一次 CTF 的端到端调用链

### 3.1 Workflow 与 Preflight

平台适配器由 `backend/platform/factory.py:18` 按 `mapping.platform` 构建；Workflow 模板/凭据字段由各平台包的 `workflow.py` 拥有，统一注册在 `backend/platform/presets.py:34`。

- `POST /api/workflows/{id}/preflight` → `backend/api/competition.py:109` → `CompetitionService.preflight`（`services/runs.py:183`）。
- `CompetitionPlatform.preflight`（`competition/platform.py:69`）负责：校验 competition/team、调用 adapter 的 `preflight` 或 `fetch_challenges`、校验 submit 映射。
- 返回内容包含 challenge 数、remote 数、限额、capabilities（submit/instances/async verdict）。
- `backend/ops/tools.py:50` 的 `platform_preflight` 是 IPC Chat 的等价入口。

### 3.2 远程 Start

`POST /api/workflows/{id}/start`（`api/competition.py:117`）→ `CompetitionService.start`（`services/runs.py:237`）：

1. 幂等键去重；一个数据库只允许一个活动 run（`uq_competition_one_active`，`schema.py:46`）。
2. `platform.preflight()` 发现题目；`select` 可限定子集。
3. 生成 `config_snapshot`（workflow spec、member 配置、限额）。
4. `create_run` → `importing`。
5. `ops._import`（`backend/ops/service.py:1190`）：为每题创建 Project、落 `origin` 事实、下载附件到 `data/artifacts/projects/<id>/attachments`、建立 `competition_challenges` 关联。
6. 已外部解出的题直接 `mark_external_solved` 并释放资源；其余 `mark_ready`。
7. run → `running`，写 `run.started` 事件，唤醒 tick。
8. 若导入异常 → run `blocked`，按 sync 周期重试。

本地单题则是 `start_local`（`services/runs.py:97`）：创建 `source=local` 的 Workflow、一个 challenge、`LocalPlatform`（`competition/local.py:8`），不下载、不建远程实例。

### 3.3 Tick 主循环

`CompetitionService.tick`（`competition/service.py:318`）大致顺序：

1. `_process_controls`：处理排队的 pause/resume/stop/refresh/steer。
2. 认领 run lease；重试失败的实例 stop；`blocked` run 若到点则 preflight 恢复。
3. heartbeat assignments。
4. 到 `next_sync_at` 时 `_refresh_unlocked`（每 `watch.sync_seconds`，默认 120s）：
   - 拉平台题目；新题导入 Project；已解出题标记 solved；平台已消失的题 `withdrawn`。
5. `_enforce_deadline`：窗口结束前 120s 进入 draining/stopped。
6. `_expire_at_competition_end`、`recover_expired_assignments`、`release_expired_assignments`、`reconcile_inflight_submissions`、`_stop_expired_challenges`。
7. 停滞上报、消息投递检查、陈旧 job 清理、project engine lease 续约。
8. `_process_plan_events`、`_sync_orchestrator_assignments`。
9. 实例续期/修复、发布 target entry。
10. `_process_submissions`。
11. `_advance_run_completion`、`_dispatch_wp`、`_schedule_projects`、`_record_observation`。

### 3.4 派席

`services/scheduling.py:196`：

- 把持久化 challenge 投影成纯调度视图 `Challenge`。
- `plan_assignments`（`policy.py:161`）给出 `Assignment(member, challenge, role, needs_instance)`。
- 容量分两部分：`max_concurrent_tasks`（本地）与平台 container limit（远程）；远程容量还要扣掉平台侧已有实例和本地 `start_pending` lookahead。
- primary 若需要远程实例且平台支持生命周期，先 `_start_instance` 再落 assignment；否则写 `instance.lifecycle_unsupported`。
- helper 会调用 `_ensure_helper_intent`（`scheduling.py:421`），优先用召回的方法库给方向，取不到就给标准 “cross-check” 任务，保证 helper 一坐下就有 Intent。
- 真正启动 Project 走 `orchestrator.start_project_async(project_id)`。
- 队列等待原因写入 `metadata.queue_reason`，便于 UI 展示。

### 3.5 成员启动与解题

`Orchestrator._tick`（`core/orchestrator.py:178`）扫描 Project：

- competition-owned Project 由 `_dispatch_project`（`core/orchestration/dispatch.py:177`）派 Intent；CTF 每项目最多 2 席。
- `_launch_member`（`core/orchestration/members.py:475`）组装 `MemberDeps`：sandbox、MCP registry、tool registry、memory、competition assignment/store、recon endpoint、job store、skills。
- 有 competition assignment 时使用 `SessionRunner`（`competition/runtime.py:18`），它是对 `AgentRuntime` 的 assignment fence。
- 无 assignment 的 standalone 用 `AgentRuntime`（`agent/runtime.py:214`）。
- Member 的 Provider 会话由 `ConversationAdapter`（`competition/conversation.py:152`）统一封装 OpenAI chat/responses、Anthropic、DeepSeek、mock；支持流式、reasoning、输出上限续写、超时/取消。

### 3.6 提交与判题

1. Member 调 `submit_flag` → `_raise_flag`（`members/execution/graph_actions.py`）→ `submit_flag_candidate`（`core/ipc.py`）。
2. Project 被 platform 关联或 run-owned → `record_pending_flag`，写 `flag_submissions`（pending），不立即 solved。
3. `CompetitionService._ingest_project_candidates` 把 pending flag 投进 `competition_submissions` 队列。
4. `_process_submissions`（`services/submissions.py:45`）：逐条调用 `platform.submit()`，按 verdict 落状态；pending/unknown 可用 `platform.query()` 对账。
5. `correct` 且 `challenge_complete`：
   - 加 goal 边；
   - `accept_verified_flag` 事务内置 `solved`；
   - 入队后处理（WP/memory）；
   - 释放席位、停实例、预启动下一题（lookahead）。
6. 多 flag 题：`challenge_complete=false` 时保持席位继续解，事件记 `challenge.flag_progress`。
7. wrong/rejected：标记候选 rejected；`FlagAlreadyRejected` 阻止同一字符串重复提交。
8. `competition_submissions` 对 `(challenge_id, candidate_hash)` 唯一，避免重复消耗平台次数。

### 3.7 Run 结束 / teardown

`services/lifecycle.py`：

- `_finish_run`（:147）：先把 gate 关掉（challenge 置 expired）→ 停 Project/释放 assignment → 并发 drain 远程实例 → drain pentest → 写 run summary → `run.finished`。
- `_enforce_deadline`（:399）：到 `ends_at - 120s` 进入 draining；paused run 直接 stopped。
- `_teardown_stopped_run`（:82）：停项目、释放席位、停实例、drain pentest，每步有短重试且失败被记录，不会卡住宿主。
- 平台返回 `ended/closed` 时 `_note_platform_closed` → `_flush_platform_closed` 直接收尾。
- 缺省 `run_deadline_guard_minutes=0`：以平台/比赛窗口为准，不用本地常量提前结束。

---

## 四、调度与状态机

### 4.1 状态表

- Run：`preflight → importing → running → (paused / blocked / draining) → finished / stopped`。
- Challenge：`discovered → ready → solving → solved / expired / withdrawn / cancelled / exhausted`。
- Assignment：`primary | helper | wp`，position 1/2；一个 Member 全局只能有一个未释放席位。
- 每题硬截止：首次派席 + 5 小时（schema 约束，`schema.py:63`）。
- WP 任务时限 10 分钟（`policy.py:10`）。

### 4.2 调度策略（`policy.py`）

- **价值密度** `value_density`（:92）：`score / expected_minutes(difficulty)`，并除以 `1 + attempts`。
- **老化** `aging_multiplier`（:76）：按首次看到题目的时间给优先级加成，默认 0.25/h、上限 3×。
- **阶段** `phase_for`（:146）：窗口尾部 35% 进入 `assault`；sweep 阶段 hard 题乘 0.1 惩罚，assault 阶段只排能塞进剩余窗口的题。
- **饥饿闸门**：等待 ≥ `scheduler_starvation_minutes`（默认 120）的题优先于新题。
- **重试配额**：`attempt_quota_per_challenge`（默认 2），欠配额的 retry 优先于全新题；`retry_at` 未到期的排最后。
- **helper 规则**：pentest 类 helper 优先；只有候选不足或无可启动新题时才给普通题加 helper。
- 容量：local capacity 与 remote capacity 分开扫描；本地满不会阻塞远程题。

### 4.3 实例与容器配额

`services/instances.py`：

- `_resolve_remote_limit`：run limits > workflow `remote_concurrency` > 平台 `instance_limit()`。
- `_prestart_lookahead`（:27）：在配额空余时最多预启动 2 个远程容器，减少换题缝隙。
- `_start_instance`（:469）：支持 start/renew/stop/rebuild 的平台才启用；否则跳过并记事件。
- `_publish_instance_entries`（:242）：把 `entry/url` 以 `target_instance` recon 消息推给该题席位，明确“只攻击这个地址，不要探测平台本身”。
- 实例过期/被重建时按 `instance_generation` 重新发布。

### 4.4 停滞与换人

`services/recovery.py`：

- watchdog 检查 session 无进展、消息未投递、job 陈旧。
- `rotate_stalled_seat`（:442）：压缩多次无进展时，把席位 handoff 或重建到新 epoch，而不是同一 Member 反复重试；Orchestrator 的 `_rotate_competition_seat`（`dispatch.py:679`）负责触发。
- 发送失败会退化为黑板事实，不丢结论。

---

## 五、Agent Harness

### 5.1 Diamond 在 CTF 的职责

`backend/core/diamond.py`：

- `bootstrap_ctf_intent`（:91）：standalone 项目的首个固定 intent（固定文本，不调用 LLM）。
- `plan_next_intent`（:223）：图状态变化时补一个后续 Intent。
- `write_wp` / `generate_wp_content`（:314/:343）：生成 WP。
- **Pentest 专用**：`planner`（`diamond_planner.py`）与 `plan_pentest_round`（:128）；CTF 不走 LLM 规划。

### 5.2 Member 的工具面

`backend/members/member_tools.py:91` 定义原生工具；比赛里最终暴露的是 19 个左右（`memory_search`/`memory_get` 在 :334 被移除，比赛 Member 不直接读跨 run 记忆）：

- 工作区/协作：`publish_fact`、`send_message`、`artifact_read`
- 执行：`bash`（60s）、`install`、`job_start` / `job_wait` / `job_status` / `job_logs` / `job_cancel`
- 工具发现：`tool_search`、`list_tools`、`get_tool`
- 技能：`skill_read`
- 图/意图：`declare_intent`、`conclude`；已确认的中间事实用 `publish_fact`
- 终端：`submit_flag`、`give_up`
- `pentest` 类另有 `pentest_board`、`pentest_add_goal`、`pentest_record_evidence`、`pentest_repair_tool` 等。

`PARALLEL_SAFE_TOOLS`（:40）只允许只读类并行；`bash` 故意不并行。终端工具严格有序。

比赛里记忆不直接给 Member：

- `_available_mcp_names`（`execution/tools.py:226`）过滤掉 `memory`；
- 调度侧 `_recall_tactics`（`services/planning.py:14`）在 idle 时检索方法并写成 plan/hint；
- 注入路径是 plan ledger / facts / teammate bumps。

### 5.3 原生执行循环

`members/execution/native.py:212`：

- Provider 工具调用 → `action_payload` → `MemberAction` → `_dispatch`。
- 每个 action 都经过 intent lease heartbeat、session writer 续约、动作签名去重、guard 检查。
- 两次 invalid action 或循环签名会 stall 并上报。
- `_dispatch_action`（`execution/dispatch.py:98`）实现 bash/install/job/artifact/MCP/memory/图/flag 等实际副作用。
- `bash` 输出有预算和 artifact 落盘；超时提示改 `job_start`。

### 5.4 持久会话

- `AgentSessionStore`（`agent/session.py:86`）保存 `agent_sessions` / `agent_events` / writer epoch / checkpoint / provider session / usage / compaction。
- `AgentRuntime`（`agent/runtime.py:214`）支持：流式 turn、工具顺序修复、截断续写、压缩、无进展轮换、事件重放。
- 比赛席位用 `AssignmentSessionWriter`（:150）绑定 `competition_sessions`，窗口外写入会被 fence。
- `context.py` 在每个 turn 边界注入 teammate 消息、job digest、facts delta、plan ledger。

### 5.5 协作与黑板

- 持久邮箱：`competition_messages` + `competition_message_cursors`（sequence + 游标 ack）。
- 实时通知：Linux 下 `ReconPublisher` 用 ZeroMQ PUB，topic 是 `challenge_id`；订阅端先重放 PostgreSQL 再收 live。
- 同步协作：`PairCoordinator` 用 gRPC over Unix socket，带 wait graph 防循环等待。
- 共享产物：`SharedWorkspace`（`competition/workspace.py:12`）按 challenge 存 `shared/`，带 SHA-256/版本/配额，写入需当前 assignment lease。
- 黑板图模型：`backend/blackboard/models.py`（Fact/Intent/Hint/Agent/AgentLink/Report/Attachment），`graph_store`/`edge_store`/`node_store` 提供事务化图操作。

### 5.6 Sugilite Curator

`backend/core/curator.py` + `agent/job_service.py` + `agent/job_digest.py`：

- 监视完成的后台 job，读取输出，生成确定性 digest（失败时也可用），可选 LLM 摘要。
- digest 在下一次 Member turn 作为 “Sugilite background-job digest” 注入。
- 原始输出仍在 job logs/artifacts 中，digest 只是索引。

---

## 六、题内工具链

### 6.1 任务镜像分层（`docker/member/Dockerfile`）

基础：`kalilinux/kali-rolling`，`IPC_TOOLSET=full|core`。core 只装 pwn/web/pentest，跳过 crypto/reverse/misc/ai 层。

| 层 | 主要内容 |
|---|---|
| 基础运行时 | `gcc/g++/make/cmake`、python3/pip/venv、php-cli、ruby、git、curl/wget、openssl、jq、xxd、file、binutils、elfutils、gdb/gdbserver、socat、strace、tcpdump、nmap、sqlmap、checksec、upx、musl-tools |
| full 限定 apt | `binwalk`、`steghide`、`exiftool`、`pngcheck`、`imagemagick`、`ffmpeg`、`sox`、`tesseract`、`tshark`、`foremost`、`radare2`、`python3-onnxruntime`、GMP/MPFR/fplll |
| Python 核心 | `pyjwt`、`jwcrypto`、`scapy`、`dpkt`、`pwntools`、`requests`、`flask`、`Pillow`、`numpy`、`capstone`、`unicorn`、`ropgadget` |
| full Python | `pycryptodome`、`sympy`、`gmpy2`、`z3-solver`、`pytesseract`、`scipy`、`angr`、`fpylll`、`volatility3`、`torch`(CPU)、`keras`、`h5py` |
| Web/渗透 CLI | `ncat`、`masscan`、`whatweb`、`nikto`、`smbmap`、`onesixtyone`、`dnsmap`、`dig`、`ldapsearch`、`snmp`、`nfs-common`、`dirb`、`sslscan`、`ffuf`、`feroxbuster`、`nuclei`、`gobuster`、`hydra`、`medusa`、`ncrack`、`john`、`hashcat`、`sshpass`、`smbclient`、`enum4linux`、`wafw00f`、`wfuzz` |
| 额外工具 | `ysoserial`、`commix`、Flask PIN helper、`sqlmap` 克隆、`one_gadget`、`zsteg` |
| 字典 | `/opt/ipc-tools/wordlists`（rockyou + 固定版本 SecLists 子集）→ `/workspace/wordlists` |
| Java | Temurin JDK 21 + Maven 3.9.9（无 Ghidra） |
| 浏览器 | `@playwright/cli` + 内置 Chromium headless shell；每次按需启动，无常驻浏览器 MCP |
| 其他 | `r2pipe`、`nuclei-templates` 固定版本、`setcap` 修复 nmap 能力 |

内核约束：

- 每题一容器，Member 共享 `/workspace/shared`；附件在 `/workspace/attachments`。
- 容器内有 `/tools.txt`，是 `backend/tools/member_tools.txt` 的副本。
- 缺工具就在容器内 `install`（apt/pip/gem/npm/go），不落宿主机。

### 6.2 注册表与目录

- `backend/tools/registry/*.yaml`：按 `web/pwn/reverse/crypto/misc/ai/osint` 分类定义工具名、exec、路径、when_to_use。
- `ToolRegistry`（`tool_registry.py:55`）加载并按 category 暴露；复合 category `web+pwn`、`pentest` 会展开多套工具。
- `catalog.yaml` + `catalog_docs/` + `ToolCatalog`（`catalog.py:54`）提供可浏览/可检索的工具文档，`memory` MCP 的 `memory_catalog` / `memory_doc` 读取。
- `scripts/check_toolchain_sync.py` 强制 Dockerfile、`member_tools.txt`、catalog、MCP 名单保持一致；`scripts/generate_catalog_docs.py --check` 校验文档。

### 6.3 MCP

`backend/core/state.py:110` 注册：

- `skills` MCP：浏览/读取技能包；
- `memory` MCP：记忆 + 工具目录检索；
- `tool_search` MCP：跨分类工具搜索；
- `tools` MCP（`solve_async` 按 category 构建）：`list_tools` / `get_tool`；
- 可选 `ret2shell` MCP：仅当 `IPC_R2S_BASE_URL/GAME_ID/USERNAME|TOKEN` 全部配置。

`ipc-mcp-server <memory|tool_search|tools>`（`mcp_server.py:91`）可独立以 stdio/SSE/HTTP 运行。`mcp_tool` 通用逃生口默认关闭（`IPC_ENABLE_MCP_TOOL=1` 才开启）。

### 6.4 技能包

`backend/skills/store.py`：

- 默认上游包 `ljagiello/ctf-skills`，固定 revision `c332c7be...`；`bootstrap()` 从镜像内置包复制。
- 文件夹：Web/Pwn/Crypto/Reverse/Misc/AI/Custom；`CATEGORY_FOLDERS` 把题目 category 映射到文件夹（`web+pwn` 同时取 Web+Pwn）。
- `catalog(category)`（:314）只注入 name/description/path；正文按需 `read_skill`（:340）。
- `skill_read` 工具只能读该技能目录内的文本资源，限制 256 KiB。
- 可选从 GitHub zip 安装新包（owner/repo + 40 位 commit），有路径穿越/符号链接/大小限制。

### 6.5 后台作业与输出

- `job_start` 通过 `TaskSandbox.exec_detached` 启动，无超时；状态/输出落在 `/workspace/.ipc/jobs/<job_id>/`。
- `job_launch_script`（`task_sandbox.py:54`）用 `set -m` 建进程组，记录 pid + starttime + status；`parse_job_probe` 把“pid 消失且无 status”判为 `lost`，绝不伪造成功。
- `job_cancel` 杀整个进程组。
- 前景 `bash` 由 `exec_bounded`（:437）包装：`timeout`、输出落文件、Python finalizer 生成截断 envelope + artifact 路径。
- 输出预算 `tool_output_bytes`（默认 16 KiB）；大输出走 `artifact_read` 分页。

### 6.6 沙箱安全边界

`backend/sandbox/guard.py`：

- `host_path` 规则始终 enforce：阻止 Windows 盘符、`/host`、宿主解释器、IPC 部署目录（源码/data/artifacts/exports/writeups）。
- `destructive` 规则复用 `backend/pentest/guard.py` 的签名；默认 `warn`，`IPC_COMMAND_GUARD_MODE=enforce` 才硬阻断。
- `install` 校验 manager、包名、数量上限。
- `network_manager.py` 支持附件里带 `docker-compose.yml`/`Dockerfile` 的题目环境；`webui_proxy.py` 把容器内 localhost 端口映射成可访问 URL，供 playwright-cli 使用。
- `runtime.sandbox_backend=local` 默认会被强制升级为 `docker`，只有 `IPC_ALLOW_LOCAL_SANDBOX=1` 才允许本地沙箱。

---

## 七、平台接入工具链

### 7.1 适配器矩阵

| 平台 | 认证 | 题目/附件 | 实例生命周期 | 提交/判题 | 特殊点 |
|---|---|---|---|---|---|
| GZCTF | `GZCTF_Token` cookie，或用户名/密码 | 原生 API、scoreboard、附件 | start/stop/renew/rebuild | submit + query | 请求体加密、team/game 作用域校验 |
| TSecBench | `BENCHMARK_TOKEN` | challenge 列表（ip:port），附件 | start/stop/renew/rebuild，上限 3 | submit + hint | VPN 连通性诊断、多 flag、hint 扣分 |
| ret2shell | token 或用户名/密码（PoW + 验证码登录） | 列表、附件 | start/renew/stop/rebuild | submit + query | 共享 10 次/5 分钟提交配额；wsrx 隧道 |
| i春秋 | 浏览器抓取 `token` | question list、附件 | start/stop/renew、团队容器上限 | submit/history | 每次请求 `SIGN` 签名 |
| nestctf（强网拟态） | token，可选 handout Cookie | checkpoint 详情、handout | 无 | 仅附件题可提交 | `with_scene` 区分容器/附件题 |
| `http_json` | 配置化 headers/secret | 通用 JSON 映射 | 无 | 按 workflow spec | 适合新平台快速接入 |
| `local` | 无 | 单个既有 Project | 无 | 本地证据判题 | one-challenge run |

### 7.2 导入 / 附件 / 判题 / 实例

- 附件下载：`platform/downloads.py:11` 并发 4、按 origin 限流 2；单题失败不拖垮整批，失败原因写进 Project origin。
- 判题：原生 adapter 直接返回 verdict；通用 workflow 走 `ops.service._submit` + `platform/verdict.py:46`，支持 success/wrong/pending 值映射和 `Retry-After`。
- 实例：`CompetitionPlatform` 只调用 adapter 显式提供的方法；没有 lifecycle 就不启用，绝不推断“删除重建是安全的”。
- 目标地址：run 层负责把实例 entry 推给 Member；Member 不应该猜测平台地址。

### 7.3 操作员 CLI（在平台包内，模块直跑）

```bash
python -m backend.platform.gzctf.check         --game 2
python -m backend.platform.gzctf.fetch_targets --game 2
python -m backend.platform.ret2shell.check         --base-url ... --game 12
python -m backend.platform.ret2shell.fetch_targets --base-url ... --game 12
python -m backend.platform.ret2shell.submit       --base-url ... --game 12 --challenge 42 --flag ... [--no-dry-run]
python -m backend.platform.tsecbench.run      --token ... --base-url ...
python -m backend.platform.tsecbench.browser_setup
python -m backend.platform.ichunqiu.browser_setup --url-key 2026qwbs10
```

- `browser_setup` 用 Playwright 持久化 profile，等人工登录后抓 token/OVPN；重依赖在 `main()` 内导入，普通安装不需要浏览器。
- `scripts/pentest_intake.py` 消费 `platform_targets/gzctf.yaml`（`fetch_targets` 产物）进入 Pentest 工作区。
- `scripts/monitor_real_competition.py` 从 PostgreSQL + API 生成本次比赛的红acted指标报告。

### 7.4 Workflow 预设

每个平台包 `workflow.py` 提供：`TEMPLATE`、`PLATFORM`、`WORKFLOW_INPUT`、`TOOL_NAME`、`TOOL_DEFINITION`、`ALLOWED_SECRET_NAMES`、`validate_mapping()`、`configure()`，可选 `build_deployment()`。

- 凭据只进 workflow secret store，不出现在 settings/聊天/run 快照。
- `preset_instructions()` 告诉 IPC 先建草稿，再用 `question` 按 `secret_name` 收集凭据。
- `scripts/check_workflow_package.py` 验证安装后（源码树外）能加载所有 workflow。

---

## 八、配置与部署

### 8.1 配置

`backend/config/config.yaml` + `models.yaml` + `limits.yaml` → `AppConfig`（`core/config.py:205`）。

关键配置：

- `diamond` / `member` / `member_backup`：模型端点；10 个固定席位偶数用 primary、奇数用 backup（`member_key_slots`）。
- `runtime`（`config.py:75`）：
  - 沙箱：`sandbox_backend`；预算：`max_turns`（0 = 不限）、`member_settle_turns`（收尾轮数，默认 2）、`max_members_per_challenge`
  - 模型：`max_output_tokens`、`context_token_limit`、`compaction_*`、`provider_*_timeout`
  - 调度：`scheduler_aging_*`、`starvation_minutes`、`attempt_quota_per_challenge`、`run_deadline_guard_minutes`
  - 实例：`run_drain_budget_seconds`、`run_drain_concurrency`
  - 注入：`facts_*`、`graph_idle_*`、`plan_*`、`memory_inject_mode`
- `limits`：`max_concurrent_tasks`（≤10）、`total_cpu`、`network`、`mem_limit`、`pids_limit`。
- `watch`：默认关闭；开启后 `PlatformWatcher`（`competition/watcher.py:38`）对 watched workflow 自动开赛，只处理 `attachments_only` 且已确认的 workflow。

常用环境变量：

| 变量 | 作用 |
|---|---|
| `IPC_ROOT` / `IPC_ARTIFACT_ROOT` / `IPC_DATABASE_URL` | 运行根、产物根、PostgreSQL |
| `IPC_TOOLSET` / `IPC_TASK_BASE` | 任务镜像档位与基础镜像 |
| `IPC_WP_JOBS=0` | 关闭比赛的 WP 席位 |
| `IPC_PARK_DIGEST=0` | 关闭 park 交接摘要 |
| `IPC_HINT_AT_ATTEMPT` / `IPC_HINT_MIN_REMAINING_MINUTES` | 买 hint 的时机与剩余窗口门槛 |
| `IPC_ALLOW_LOCAL_SANDBOX=1` | 允许 host 本地沙箱（仅开发） |
| `IPC_COMMAND_GUARD_MODE=enforce` | destructive 规则硬阻断 |
| `IPC_MEMBER_DOCKER_NETWORK` | 任务容器加入的共享网络 |
| `IPC_MAX_COMPACTIONS_PER_ATTEMPT` | 压缩硬上限 |
| `IPC_ENABLE_MCP_TOOL=1` | 打开通用 MCP 调用逃生口 |
| `IPC_R2S_*` / `IPC_GZ_*` | ret2shell / GZCTF 部署默认（可选） |

### 8.2 部署

`docker-compose.yml`：

- `ipc-postgres`：PostgreSQL 16。
- `ipc-task-image`：构建 `ipc-task:latest`（任务镜像，构建即退出）。
- `ipc-app`：FastAPI + `alembic upgrade head`，挂载 `./data`、`backend/config`、`/var/run/docker.sock`。
- 应用镜像 `Dockerfile`：python:3.12-slim + docker-cli + `pip install -e ".[docker]"`，可选安装 `wsrx`。

---

## 九、测试与 CI/E2E 工具链

### 9.1 测试分层

- 比赛核心：`test_competition_*.py`（api/transport/collab/slots/store/policy/deadline/restart/watch/local/uds/migration/monitor）。
- 平台：`test_gzctf*.py`、`test_tsecbench.py`、`test_ret2shell.py`、`test_ichunqiu.py`、`test_nestctf.py`、`test_platform*.py`。
- Agent：`test_member_*.py`、`test_agent_*.py`、`test_orchestration.py`、`test_plan_*.py`、`test_fact_injection*.py`、`test_park_*.py`。
- 沙箱/工具链：`test_command_guard.py`、`test_toolchain_sync.py`、`test_catalog.py`、`test_skills.py`、`test_docker_compose.py`、`test_image_policy.py`、`test_capability_boundaries.py`。
- 前端/契约：`tests/js/ctf_graph_checks.mjs`、`pentest_checks.mjs`、`test_ipc_mcp_contract.py`、`test_verdict_contract.py`。
- E2E：`tests/test_e2e_native.py` + `scripts/e2e_native.py`（无 Docker）、`docker-compose.e2e.yml`（假平台 + Playwright）。

### 9.2 CI（`.github/workflows/ci.yml`）

- lint：ruff、compileall、Alembic SQL、compose config、JS checks、workflow package、toolchain sync、catalog docs。
- test：PostgreSQL 服务 + `pytest --require-postgres` + 覆盖率地板（`scripts/check_coverage.py`）+ PostgreSQL 隔离测试。
- package-smoke：安装包后验证 workflow 加载。
- e2e：起 `docker-compose.e2e.yml`，跑 Playwright 比赛/WP 验收。
- required-checks：所有 job 必须成功。

### 9.3 运维/验收脚本

- `scripts/check_toolchain_sync.py`：镜像/清单/catalog/MCP 同步。
- `scripts/generate_catalog_docs.py --check`：catalog 文档完整性。
- `scripts/check_workflow_package.py`：安装态 workflow 可加载。
- `scripts/task_image_acceptance.sh` / `task_image_e2e.sh`：任务镜像验收。
- `scripts/monitor_real_competition.py`：真实比赛指标与脱敏报告。
- `scripts/sync_tsecbench_bundle.py`、`seed_memory.py`、`ai_smoke.py`、`pentest_intake.py`。

---

## 十、关键设计边界（读代码时最值得记住的）

1. **单一调度循环**：CTF 不再有第二套执行路径；`start_local` 也只是把 Project 包装成 run。
2. **run 是控制面**：Project 的 start/pause/stop/delete 在 run-owned 时返回 409 并指向 `/api/runs/{run_id}/...`。
3. **平台是只读目标**：只有平台适配器能访问平台；Member 只拿到实例地址；提交必须走 run 的提交台账。
4. **判题不可绕过**：平台题以平台 verdict 进入 solved；本地题以 goal 边 + verified flag。
5. **容器是执行边界**：host path 永远阻断；`local` 沙箱需显式 opt-in；附件/产物只在容器 workspace。
6. **持久化优先**：所有协作先落 PostgreSQL，再发 ZeroMQ/gRPC；崩溃后可按 sequence 重放。
7. **席位是 fence**：assignment/session/lease/epoch 决定谁可以写；轮换用 handoff/rebuild，不重复同一死路。
8. **后处理与解题解耦**：WP、memory、监控失败不改变已确认 flag。
9. **平台逻辑必须留在 `backend/platform/<name>/`**：共享层只做注册、透传和通用字段（见 `backend/platform/AGENTS.md`）。

---

## 十一、建议阅读顺序

1. `backend/competition/service.py` — 先看 tick 全貌。
2. `backend/competition/services/runs.py` + `scheduling.py` — run 创建与派席。
3. `backend/competition/policy.py` — 纯调度算法。
4. `backend/competition/services/submissions.py` + `lifecycle.py` — 判题与收尾。
5. `backend/core/orchestration/dispatch.py` + `members.py` — Project/成员启动。
6. `backend/members/execution/native.py` + `member_tools.py` — Member 实际怎么解题。
7. `backend/sandbox/task_sandbox.py` + `docker/member/Dockerfile` — 执行与工具链。
8. `backend/platform/adapter.py` + `factory.py` + 任一 `platform/<name>/adapter.py` — 平台接入范式。
9. `backend/ops/service.py` 的 `_import` / `_submit` — 题目导入与通用提交。
10. `docs/ctf-mode.md` + `docs/pentest.md` — 设计意图与模式边界。

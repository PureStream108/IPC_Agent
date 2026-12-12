# Python 核心模块重构

## 业务边界

CTF 的入口是确认后的 Workflow 或本地单题。CompetitionService 创建或恢复
CompetitionRun，同步题目，按容量派 primary/helper，管理远端实例，提交候选 Flag，
按平台判题结果结题。回收（park）保留工作区和会话，释放席位与容器；当前只有连续空计划判据会停题。
比赛结束需要收敛项目、席位、实例、后台作业及 Pentest，最后生成运行摘要。

Pentest 由 Orchestrator 的 Board 推进目标、证据、独立复核和完成状态。
Orchestrator 同时负责共享的项目启动、资源和租约、Member 派工、park 收敛及后处理。
BaseMember 是两条业务共享的执行入口，负责模型执行、工具调用、事实注入和进度恢复。
CompetitionStore 负责短事务、revision 检查、按 run 加锁，以及 assignment/session 的写入隔离。

## 实施方案

1. 先运行现有测试，使用独立 PostgreSQL 容器，记录改动前失败。
2. 按业务能力提取模块，保留 CompetitionService、CompetitionStore、BaseMember、
   Orchestrator 的原路径、构造方式和方法签名，继续使用 Python。
3. 比赛服务拆为运行生命周期、实例、调度、席位恢复、提交、产物和监测；
   数据访问拆为 run、assignment、session、submission、message 和 writeup。
4. Member 拆为旧执行循环、原生执行循环、动作分发、工具、上下文和进度恢复；
   Orchestrator 拆为项目生命周期、租约、派工、park、Pentest、后处理和 Curator。
5. 保持 SQL、事务边界、锁、线程池和状态归属不变，以显式继承的能力模块组织代码。
   每个模块只承担一个业务方向，不使用动态方法注入、通配导入或运行时模块代理。
6. 更新覆盖率统计范围，确保移动后的代码仍受 agent-core 覆盖率门槛约束。
   运行回归测试、导入/静态检查，并记录规模与验证结果。

## 约束

- 当前工作区已有大量未提交功能修改；本次以工作区内容为基准，不覆盖或撤销这些修改。
- 不改接口、数据库结构、调度策略、提示词、Flag 判定或 park 语义。
- 能力模块共用入口对象已有的状态和锁；构造与资源所有权仍由入口类负责。
  内部能力模块不单独实例化，不增加一层会改变事务范围的 repository 调用。
- 后续功能进入对应能力模块；入口保留组装、初始化和主循环。

## 代码导航

| 原入口 | 内部目录 | 职责与模块 |
| --- | --- | --- |
| `competition/service.py` | `competition/services/` | `runs` 导入与控制；`lifecycle` 截止与收敛；`instances` 准备与续期；`instance_cleanup` 停止与重试；`scheduling` 派席与 park；`recovery` 看门狗与席位恢复；`submissions` 提交与判题；`artifacts` 摘要、提示与 WP |
| `competition/store.py` | `competition/repositories/` | `runs` 运行与题目状态；`assignments` 席位及写入租约；`sessions` 事件、回合与检查点；`submissions` 候选与判题事务；`messages` 消息与游标；`writeups` WP 作业；`views` 监测与快照 |
| `members/base_member.py` | `members/execution/` | `legacy` / `native` 执行循环；`dispatch` 动作路由；`sessions` 持久会话与消息回放；`progress` 租约与进度；`jobs` 后台作业；`environment` 工具探测与安装；`tools` 技能、查询与修复；`graph_actions` 意图、Flag 与动作指纹；`context` 事实注入与模型上下文 |
| `core/orchestrator.py` | `core/orchestration/` | `projects` 启动恢复；`leases` 调度隔离；`members` Member 与 Curator 协作；`dispatch` 派工、退避与 Future 回收；`parking` park 收敛；`completion` 判题及后处理；`pentest` Board 与证据流程 |

2026-11-16 增量入口：`memory/recall.py` 提供比赛与独立 Pentest 共用的事实驱动方法召回；
`competition/recall.py` 保留旧调用兼容。`competition/collaboration.py` 负责统一项目／会话寻址
和 Board 事件落箱，持久化与重放仍在 `repositories/messages.py`，两类 Member 通过同一个
`ReconSubscriber` 和 `members/execution/sessions.py` 消费。独立任务身份登记在
`member_message_sessions`，不需要伪造比赛席位。

目录内的 `support.py` 放置共享数据类型、常量和纯函数。原入口继续显式导出原有
数据类型和辅助函数。能力之间通过同一实例的方法协作，不互相导入入口类，避免循环依赖。
测试替换某个能力使用的模块依赖时，应 patch 依赖的实际定义模块；
例如判题收尾故障注入现在位于 `competition.services.submissions`。

采用能力模块而不是额外对象，是为了保持现有的锁、回调和事务归属。
这一步解决职责和文件导航问题，共享状态的耦合仍存在；后续若要独立复用某项能力，
应先明确输入输出和状态所有权，再演进为组合对象。能力模块不定义构造函数，
也不覆盖其他能力的方法；`test_capability_boundaries.py` 对这两项约束做检查。

```mermaid
flowchart LR
    Workflow[Workflow / 本地单题] --> Competition[CompetitionService]
    Competition --> Store[CompetitionStore / repositories]
    Competition --> Orchestrator[Orchestrator]
    Orchestrator --> Member[BaseMember / execution]
    Orchestrator --> Board[Pentest Board]
    Member --> Runtime[AgentRuntime / SessionRunner]
    Member --> Sandbox[任务沙箱 / 后台作业]
```

## 规模变化

| 入口 | 重构前 | 重构后 |
| --- | ---: | ---: |
| `backend/competition/service.py` | 4,570 | 434 |
| `backend/members/base_member.py` | 3,734 | 210 |
| `backend/core/orchestrator.py` | 3,758 | 275 |
| `backend/competition/store.py` | 1,959 | 104 |

四个入口共从 14,021 行降到 1,023 行；业务代码迁入 32 个能力模块和对应的
共享定义文件，并未删除业务功能。新增文件共 40 个（含包入口）；最大模块 814 行。
411 个原有方法均保留，方法签名和装饰器经过 AST 比较；409 个方法的 AST 完全一致，
另外两处仅将原类名的静态引用改为其所属能力类，避免反向导入入口。

## 首轮验证

- 改动前无数据库基线：859 passed、470 skipped、1 failed。
- 重构后无数据库回归：863 passed、4 skipped、466 deselected、1 failed。
  两次失败均为 Windows 上 `test_cancel_kills_the_whole_process_group` 的子进程未启动；
  该测试在 Linux 容器内单独运行通过。
- 能力边界与覆盖率门禁：11 passed。额外 4 项门禁用例验证新目录在 Windows / POSIX
  路径下均计入 agent-core；另 4 项能力检查验证构造函数归属与方法唯一性。
- park / run drain / summary / Curator 数据库补验：23 passed。
- 主体业务回归：318 passed，覆盖比赛 API、协作、截止、单题接管、重启、派席、
  Store、监测、Member 双执行循环、Orchestrator、Pentest、平台判题、事实注入和 park 重排。
  与上一项共 341 项通过；这两组使用独立的原生 PostgreSQL 测试集群，逐测试隔离 schema。
- 涉及文件的 Ruff、全仓 compileall、四个原入口的独立进程导入检查通过。
  全仓 Ruff 另有 68 项既有 E402，位于本次拆分范围以外。
- wheel 构建成功，逐项确认 40 个新增 Python 文件均被打包。
- Linux 扩大回归发现 `test_memory_derive_writes_to_export_dir` 依赖文件遍历顺序，
  加载内置 seed 后第一个笔记不一定是新增测试笔记；使用改动前保存的四个模块也复现失败。

额外全量基线和 Linux 全量探测在确认既有失败后停止，未完成全量测试；
上面的 341 项业务回归和无数据库回归均已执行结束。本次未修改无关失败，
也未下调覆盖率基线。原始结果保留于 `data/refactor-*.log`，
业务回归 JUnit 位于 `data/exports/refactor-integration.xml` 和
`data/exports/refactor-lifecycle.xml`。临时 PostgreSQL 进程已停止，测试容器与测试镜像已删除。
原生测试集群目录的递归删除被自动审批策略拦截，因此保留在系统临时目录；
改动前源码快照也保留在系统临时目录，便于后续核对。

## 续测与 Docker E2E

使用当前源码重新构建 `ipc-refactor-app:validation`，以独立的
`ipc-refactor-e2e` Compose project 运行 PostgreSQL、fixture 平台、应用和 Chromium。
正式应用的数据卷和数据库未用于测试。

- Linux / Python 3.12 全量 pytest 已完整结束：**1335 passed、3 skipped、0 failed**，
  耗时 989 秒。全部 PostgreSQL 用例启用，逐用例隔离 schema。
  三项跳过分别是可选的原生 E2E 和两项 Docker 验收；后两项另行以
  `--require-docker` 执行并通过。原生 E2E 未运行，本轮运行的是 Docker E2E。
- 覆盖率门禁通过，未下调基线：agent-core **82.04%**（4736/5773，基线 81.33%），
  competition **81.97%**（3877/4730，基线 80.93%）。
- Docker 浏览器 E2E 通过，退出码 0：比赛派席、沙箱命令、Memory MCP、平台判题、
  WP 作业与结束事件、消息积压归零、席位释放、Pentest 资产/证据/发现/复核、
  WP 实时更新、CTF 图谱交互及移动端布局均通过。
- Tsecbench fixture 的双 Flag 测试观察到部分完成状态，随后确认两个 Flag 正确，
  最终关闭实例一次，未提前结束题目。
- 复核截图后加强浏览器断言：Runs 面板点击 Refresh 后必须显示 `finished`，
  全部题目必须显示 `solved`。清空本次专用 E2E 环境后重新执行，仍然通过。
- 任务镜像的 CLI E2E 和工具验收：2 passed。
- 安装 wheel 后的平台工作流导入、工具链同步、98 份工具目录文档和四组前端 JS 检查通过。
- 全仓 Python 编译、离线迁移 SQL 生成、两份 Compose 配置检查通过。
  本轮修改的测试文件与重构模块 Ruff 通过；全仓 Ruff 仍有首轮已记录的 68 项 E402，
  因此不能将全仓 lint 标记为通过。
- 修复 `test_memory_derive_writes_to_export_dir`：按 API 返回的 Memory ID 查找导出文件，
  避免内置 seed 和文件遍历顺序影响断言；没有更改 Memory 导出行为。

最终浏览器证据位于 `data/exports/refactor-e2e/final/`，含 `result.json`、
`tsecbench-result.json`、`pentest-result.json`、`run-events.json`、截图、
`trace.zip` 和 Compose 日志。镜像 ID 位于
`data/exports/refactor-validation/images.json`。E2E 容器和专用数据卷已清理。

全量结果、JUnit、覆盖率 JSON 与门禁日志位于 `data/exports/refactor-validation/`：
`pytest-summary.json`、`pytest-full.log`、`pytest-full.xml`、`coverage.json`、
`coverage-gate.log`。任务镜像结果位于 `data/exports/refactor-task-image.xml`。
以上完整回归结果替代首轮“全量测试未完成”的状态；首轮记录保留用于说明基线。

复现检查的主要命令（pytest 需独立 `IPC_TEST_DATABASE_URL`）：

```bash
python -m pytest -q --require-postgres --cov=backend --cov-branch --cov-report=json
python scripts/check_coverage.py
python -m pytest -q --require-docker tests/test_task_image_e2e.py
```

本轮仅修正 Memory 导出测试和加强浏览器 E2E 的最终状态断言，未改动生产业务行为。

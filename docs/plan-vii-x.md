# VII–X 审核与实施记录

> 本文保留旧阶段的设计与验收记录。2026-11-16 后续实现已将“种子标题白名单召回”
> 扩展为事实驱动的短方法召回，并将独立项目与比赛的成员消息、Board 增量统一到
> competition 收件箱。当前行为与兼容配置见 [Pentest 文档](pentest.md)，本次计划见
> [plan.md](../plan.md)。

## 审核结论与修订

方案的确定性调度方向可行，实施时修订了以下边界：

1. **报告和任务结束去重**：一次 solve 使用唯一 task id；报告与结束共享一条空转观测。保存最近 64 个 task id，覆盖 primary/helper 交错回调，事件游标保证重启后不重复处理。第一次执行前建立黑板基线，不能把初始 origin/goal 当作新进展。
2. **裁决范围**：只裁决该任务开始前已经存在的方案；本次报告产生的方案留到下次任务。报告和消息本身不算有效 graph action，事实、结论、flag、pentest 记录才算。签名仍按事实、已结论 Intent 和 flag 三项计算。
3. **同序号更新**：回灌版本包含 seq、outcome、misses、retired_at；仅记录最大 seq 会漏掉同一方案的约束收紧。原生会话将中途回灌写入会话事件，并在 checkpoint 中保存版本。
4. **事务边界**：run advisory lock 内分配 `MAX(seq)+1`，因此无需通过冲突重试维持唯一性。记忆召回、模型调用、资源清理均在台账事务外执行，避免小连接池和被围栏阻塞的成员耗尽连接。用单连接池回归验证召回位置。
5. **负责人保留**：一个派工批次为可用的方案负责人预留席位，防止前面的新题先占掉该成员。真正不可用时换人并记录事件。显式零步基础设施故障不消耗尝试配额。
6. **记忆开关含义**：`off` 关闭指挥层召回；竞赛执行层始终不能恢复跨局记忆正文读取。原文“off 时完全恢复旧行为”与隔离目标冲突，采用此定义。旧动作解析保留非竞赛兼容性；`memory_catalog` 只列类别等元信息，保留给确定性 MCP E2E，不能读取记忆条目。
7. **复位与停表**：仅当前 revision 的 running/paused run 可以复位；不重置平台 deadline。同步和异步复位都不在同一控制 tick 派工。`exhausted` 是终态，平台同步和 run 到期处理不会改写它。
8. **观测**：最终 `run.summary` 事件在 `run.finished` 之前写入，文件与事件都含 exhausted 数、历次四态裁决计数、ignored 比例、重复任务比例、binding 事件计数。`run.finished` 之后没有新的摘要事件。
9. **许可证表述**：AGPL 允许商用；原文“商用需单独授权”不准确。保留只借机制、不复制对方代码的实现边界，并修正许可证说明。

## 实现入口

| 功能 | 文件 |
| --- | --- |
| 签名增长、四态优先级、精确重复匹配 | `backend/competition/plans.py` |
| 台账、唯一序号、成员通知、复位、指标 | `backend/competition/repositories/plans.py` |
| 事件消费、空转判定、收紧、清理、人工 steer | `backend/competition/services/planning.py` |
| 排队、负责人预留、helper 方向 | `backend/competition/policy.py`、`services/scheduling.py` |
| 纯渲染与成员接入 | `backend/members/plan_ledger.py`、`base_member.py`、`execution/` |
| 战术名白名单召回 | `backend/competition/recall.py` |
| 启动 schema 与迁移 | `backend/competition/schema.py`、`backend/persistence/migrations/versions/20261114_0020_competition_plans.py` |

执行 `alembic upgrade head` 到 `20261114_0020`。迁移包含台账和 `reset_exhausted` 控制动作约束；可回退到 `20261113_0019`。内置记忆 JSON 也加入 wheel 包数据。

## 控制接口

`POST /api/runs/{run_id}/reset_exhausted`，请求体 `{"revision": <当前版本>}`，复位本 run 的所有 exhausted 题目。支持已有异步 `operation_id` 协议。

`POST /api/runs/{run_id}/steer`，请求体包含 `revision`、`challenge_id`、`directions`（最多 4 条）、`must_intents`（本题真实 Intent id）及 `ban_repeats`。steer 为同步操作，不接受异步 `operation_id`。硬禁用匹配完整命令或精确 URL 路径，不使用宽泛子串前缀。

配置位于 `runtime`，默认值：

```yaml
graph_idle_empty_plans: 6               # 0 关闭空转判定
graph_idle_job_progress_seconds: 300
plan_ledger_max_items: 8
plan_ledger_budget_chars: 800
plan_bind_refresh_misses: 3
memory_inject_mode: scheduler          # off 关闭召回
memory_recall_limit: 3
memory_recall_item_chars: 120
```

## 验证

新增测试覆盖纯规则、预算裁剪、跨回调去重、并发序号、真实 Member 报告入账、硬禁用、记忆隔离、park digest、迁移回退升级、同步/异步复位及 18 题机制回放。

复现实测命令（数据库使用独立 PostgreSQL 测试实例，每个测试再隔离 schema）：

```powershell
$env:IPC_TEST_DATABASE_URL='postgresql://postgres@127.0.0.1:15437/ipc_test'
python -m pytest -q -n 4 --timeout=240 --timeout-method=thread --require-postgres --require-docker --cov=backend --cov-branch --cov-report=json
python scripts/check_coverage.py
```

测试插件已加入 `[dev]` 依赖。运行上面的命令前，需启动独立 PostgreSQL 测试实例和 Docker 引擎。原生 E2E 按 `docs/e2e-native.md` 配置 `IPC_E2E_PG_BIN`，并设置 `IPC_E2E_PLAYWRIGHT_MODE=require`；本轮已将原生 E2E 纳入全量测试。

原生 E2E 的两阶段平台/Member 流程和强制 Playwright 已通过；Docker `ipc-task:latest` 的任务镜像验收与 CLI E2E 两项均通过。最终原生验收报告在 `data/exports/plan-e2e-acceptance/report.json`，全量测试 JUnit 在 `data/exports/plan-acceptance.xml`，汇总在 `data/exports/plan-validation.json`。

18 题脚本化回放使用 PostgreSQL 和真实 CompetitionService：包含 6 个有进展样本、6 个无收益样本、3 个偏差后恢复样本、3 个空会话样本。关闭 VII 时 exhausted 为 0，阈值 6 时为 9；两组都有 3 次收紧、9 个 oracle，指标进入 `run.summary`。这些是机制验收数据，不能解释为真实模型成功率、人工误杀率或真实重复命中率降幅。

2026-11-15 最终结果：

| 验证 | 结果 |
| --- | --- |
| 全量，含真实 PostgreSQL、Docker、原生 E2E 与强制 Playwright | **1393 passed，3 skipped**，528.03 秒 |
| Linux 补验 Windows 跳过的 UDS、IPC socket、文件权限等检查 | **39 passed** |
| 最后补充的嵌套 MCP URL 禁用规则及相关纯规则 | **35 passed** |
| Agent 核心覆盖率门槛 | **82.28%**（4814/5851 行），超过 80% 下限及 81.33% 基线 |
| 竞赛模块覆盖率门槛 | **82.27%**（4219/5128 行），超过 80% 下限及 80.93% 基线 |
| Ruff、compileall、离线迁移 SQL、前端 4 组检查、Compose 配置 | 通过 |
| wheel 构建、安装后平台冒烟、工具链同步、目录文档校验 | 通过 |

覆盖率合并了全量和最后 35 项规则检查，原始 JSON 在 `data/exports/plan-final-coverage.json`。新增代码、迁移、记忆种子 JSON 及测试插件依赖均已验证进入 wheel。

环境排错记录：多轮测试在 Windows 原生 PostgreSQL 上积累大量 relation 文件，`DROP DATABASE` 等待检查点超过 240 秒，导致迁移冒烟测试的 pytest worker 退出。改用独立的临时容器 PostgreSQL 后，该测试单独在 3.47 秒通过，最终全量也完整通过；并未修改超时门槛或跳过该测试。测试服务在验收后停止，E2E 子进程及临时数据库由 harness 清理。

# 代码消融整理与实验方案

日期：2026-11-23。基准是当前工作区，包含已有未提交修改。

本轮完成代码盘点、引用核查和针对性基线验证，先提供可审查的清单；生产代码尚未删除或改写。下面的消融分组是待执行实验，不是已经证明等价的修改。

## 结论与优先级

建议顺序是：**无调用叶子代码 → 重复入口和包装 → 没有生产消费者的实现 → 继承结构实验**。

最明确的清理项是 9 个仓内仅有定义的符号，以及其中一个工厂独占的两个空回调，定义区合计 60 行。结构上，四个核心入口继承了 34 个 Mixin，仍共享原对象的字段、锁和资源；这是文件拆分，尚未形成独立状态边界。不能把入口文件变短视为复杂度已经降低。

目前证据不足以认定整条 legacy 执行链、数据库围栏、平台接口或消息重放可以删除。也没有证据支持删除某个第三方依赖。

## 盘点基线

| 项目 | 当前观察 |
| --- | --- |
| Python 静态解析 | `backend/`、`tests/`、`scripts/` 共 390 个文件，全部解析成功 |
| 后端规模 | 251 个 Python 文件、56,037 行，包含空行、注释、迁移和生成代码 |
| 前端范围 | `index.html` 3,207 行，`pentest.js` 616 行；本轮没有证明前端函数可删除 |
| 明确再导出 | 四个入口中有 52 项 `from ... import X as X` |
| 未使用导入/局部变量 | Ruff `F401,F811,F841` 检查 `backend/`、`scripts/`，0 项，退出码 0 |
| 针对性测试 | 72 passed、6 skipped、0 failed，退出码 0 |

AST 首轮产生了 154 个没有直接 Name/Attribute 读取的定义，其中包含路由、验证器和动态回调。因此，这个数字不能当作死代码数量。候选项再经过全文符号搜索，覆盖后端、测试、脚本、Docker、前端、CI、配置及现有文档。

“仓内没有消费者”仅描述当前代码，不证明外部脚本没有导入这些接口。

## 第一组：可优先做删除实验的叶子代码

以下 9 个符号在核查范围内都只命中自己的定义，没有找到调用、导入、字符串寻址或文档声明。

| 文件与位置 | 符号 | 建议与边界 |
| --- | --- | --- |
| `backend/agent/session.py:61` | `project_task_key` | 删除未接入的 task-key 辅助函数；保留现用的其他 task-key 构造 |
| `backend/agent/session.py:154` | `AgentSessionStore.sessions_for_task` | 删除无消费者的查询接口；保留现用的 active-session 查询 |
| `backend/agent/runtime.py:433` | `AgentRuntime.record_checkpoint` | 删除一层无消费者转发；保留实际 writer 的 checkpoint 持久化 |
| `backend/competition/repositories/runs.py:332` | `RunRepositoryMixin.challenge_for_project` | 删除无消费者查询方法；不改题目归属语义 |
| `backend/core/ipc.py:259` | `verify_postprocess` | 删除无消费者旧校验封装；保留正在使用的 `validate_writeup` 和后处理链 |
| `backend/ops/tools.py:187` | `tool_prompt` | 删除未使用的工具目录 JSON 渲染；保留 `tool_definitions` |
| `backend/pentest/diamond_actions.py:47` | `empty_hooks` | 删除未使用的空 hooks 工厂，并连带删除仅供它使用的 `_noop`、`_noop_log` |
| `backend/pentest/diamond_policy.py:50` | `Caps.free_seats` | 删除未被读取的属性；不改实际席位容量判定 |
| `backend/pentest/state_doc.py:161` | `latest_path` | 删除未使用的路径封装；保留 STATE 的实际读写入口 |

合计涉及 8 个文件、11 个定义，60 行包含装饰器、不包含定义之间的空行。实际 patch 还需按删除后的引用清理专属导入，不能预先把额外行数算作收益。

这组是高置信度候选，尚未执行删除；没有测试覆盖某个无调用函数，不等于删除后已完成行为验证。

## 第二组：重复入口、包装与未接入实现

### 2.1 四个入口的兼容再导出

| 入口 | 显式再导出数 | 入口自身未使用、也未检出旧入口消费者的候选数 |
| --- | ---: | ---: |
| `backend/competition/service.py:22` | 13 | 2 |
| `backend/competition/store.py:9` | 6 | 2 |
| `backend/members/base_member.py:23` | 29 | 22 |
| `backend/core/orchestrator.py:24` | 4 | 1 |
| 合计 | 52 | 27 |

候选包括 `PARK_DIGEST_SYSTEM_PROMPT`、`TERMINAL_RUN_STATES`、`_SECRET_KEYS`、`WRITER_LEASE_SECONDS`、`PostprocessLeaseLost`，以及 BaseMember 入口里的工具正则、预算常量等。完整名称与引用位于 `reexport-audit.json`。

处理方式：保留真实定义和有消费者的公共导出，优先移除没有消费者的旧入口别名。`MemberDeps`、`SolveResult`、`CompetitionConflict` 等仍被使用，不能整块删除 import 列表。显式再导出是有意的导出声明，前面的 Ruff 结果不能替代这项审查。

这部分与上一轮“保留原路径和导出”的兼容目标有关系，应作为单独的接口收缩实验记录，而非普通未使用 import 修复。

### 2.2 `SessionWatchdog`：生产逻辑使用纯函数，包装类只被测试使用

位置：`backend/agent/watchdog.py:96`，类定义区 44 行。

当前生产侧在 `competition/services/recovery.py:301` 直接调用 `classify`、`diagnosis`；API 也调用 `classify`。`SessionWatchdog` 只被 `tests/test_agent_watchdog.py` 导入和实例化，构造器保存的 `competition_store` 也没有被其方法读取。

建议实验：删除包装类，保留 `Verdict`、`classify`、`diagnosis` 和实际恢复链。测试改为覆盖仍受支持的规则与生产调用效果；不能为保留一个未接入的类而继续维护它的专属测试。

### 2.3 `SharedWorkspace`：实现完整，但当前没有生产调用者

位置：`backend/competition/workspace.py:12`，模块共 168 行。

全文命中只有定义、`test_competition_restart.py` 与 `test_competition_store.py` 的导入/实例化。未发现应用代码创建 `SharedWorkspace`。它实现数据库元信息、文件哈希、配额、版本冲突和文件恢复，是一套有成本的持久化能力。

建议列为独立删除/归档实验。当前实际工作区文件链路位于 sandbox 与 Member 执行代码，应验证其仍能共享产物、恢复任务及协作传递文件。

**不要顺带删表或旧迁移。** `competition_artifacts` 仍被 `repositories/views.py:103` 查询，也存在 schema 和历史迁移引用。应用实现无构造者，不代表持久化兼容关系也消失了。本轮没有运行这些数据库集成用例，不能给这项标注“安全删除已验证”。

### 2.4 原生执行中构造完整旧 schema，但只读取名称

位置：`backend/members/execution/native.py:36`、`:243`、`:274`、`:280`。

`_native_action_tool()` 返回完整 `member_action` schema；当前调用处只读取 `tool["name"]`，传给 runner 的工具列表来自 `tools_for_category(category)`。

建议实验：消除完整旧 schema 的构造，将兼容分支直接使用的工具名保留为单一常量。`member_action` 的参数展开分支仍然存在，不能把这个函数误判为完全无调用，也不能把名称匹配与嵌套 `args` 兼容一起删除。`test_member_edges.py:235` 还直接断言这个旧 helper，需要改为验证执行行为。

### 2.5 两处兼容入口可以收敛，但当前都有人用

- `backend/competition/recall.py:5`：7 行模块仅转发 `memory.recall.recall_methods`。消费者包括生产侧 `services/planning.py` 和 `test_memory_layering.py`。可将仓内调用迁至真实定义；这是有调用的兼容层收缩，不属于死代码。
- `backend/ops/presets.py:1`：64 行主要为再导出。API、Ops service、打包检查和多组测试仍使用这个路径。可统一仓内导入；该文件明确承诺稳定旧入口，删除路径必须被视为兼容性变化。不要同时在多个模块维护两套 registry。

## 第三组：继承结构需要消融验证，不能仅按文件数判定

| 入口 | 当前入口行数 | Mixin 数 | 所在内部目录的文件数 / 总行数 |
| --- | ---: | ---: | --- |
| `CompetitionService` | 438 | 9 | `competition/services/`：11 / 4,702 |
| `CompetitionStore` | 106 | 8 | `competition/repositories/`：10 / 2,492 |
| `BaseMember` | 240 | 10 | `members/execution/`：12 / 3,966 |
| `Orchestrator` | 275 | 7 | `core/orchestration/`：9 / 3,675 |

内部目录统计包含 `__init__.py` 与 support 文件。四个入口共 1,059 行，内部目录共 14,835 行；不能只汇报入口行数来衡量简化。

已观察到的隐式依赖例子：

- `ProjectDispatchMixin` 有 37 个 `self` 读取属性名不在自身方法集合中。
- `CompetitionSchedulingMixin` 有 26 个，`MemberDispatchMixin` 有 23 个。
- `LegacyExecutionMixin` 只有一个方法，但读取 22 个不在自身方法集合中的属性名。

这些数字包括宿主字段与其他能力方法，只用于显示理解一个模块仍需追踪宿主对象，不能解释为缺陷数量。现有 `test_capability_boundaries.py` 检查构造器归属和方法遮蔽，没有证明状态边界已独立。

建议从一个业务连续的局部开始：把 `InstanceAllocationMixin` 与 `InstanceCleanupMixin` 做一次合并实验，保留原对象、方法名、锁和线程池，比较服务的 Mixin 数 9→8，以及实例生命周期代码的查找跳转和文件长度。只有导航负担实际减少且回归等价才采纳，不能预设合并必然更好。

不建议直接把所有模块并回四个大文件，也不建议为这次清理新增通用 Context、ServiceLocator、插件系统或更多委托对象。

## 需要保留的真实边界与误报

| 代码 | 已找到的实际用途 / 保留原因 |
| --- | --- |
| `AssignmentSessionWriter.record_provider_progress` | `agent/runtime.py:1093` 通过 `getattr` 获取，用于记录 provider 进度 |
| `drain_pentest_projects` | `competition/services/lifecycle.py:257` 通过 `getattr` 调用 |
| `rotate_stalled_seat` | `core/orchestration/dispatch.py:688` 动态获取，参与卡席恢复 |
| legacy Member 执行循环 | `_streaming_enabled` 仍提供无 `turn` adapter 与回退分支；测试明确覆盖双驱动 |
| `_native_action_tool` 的名称兼容 | 原生执行仍读取它的 `name`；可缩减构造，不能直接删除分支 |
| `PentestHooks`、纯策略与执行动作 | Orchestrator 实际装配 callbacks，用于隔离决策与副作用；仅空工厂无调用 |
| `SessionRunner` / `AssignmentSessionWriter` | 真实构造比赛 writer，承载 assignment 归属；并非单纯名字不同的空壳 |
| 平台 registry / adapter | 多个平台与通用 HTTP/local 路径仍在用，平台目录约束要求隔离差异 |
| 路由、Pydantic validator、HTTP handler | 框架动态调用，不适用“无直接 Python 引用即删除”的判断 |
| 测试 fixture、mock、回放 | 测试基础设施本来就由测试调用，不能按生产引用数直接删除 |

## 实验矩阵与采纳条件

每个实验均与同一工作区快照 B0 单独比较，先识别单项影响，再测试合并候选；不能把多项改动一起删完后只看测试总数。

| 组 | 单一变化 | 匹配验证 | 预期收益与采纳条件 |
| --- | --- | --- | --- |
| B0 | 当前工作区 | 保存文件哈希、基线 stdout/stderr、退出码 | 已完成针对性基线；数据库/E2E 基线仍待正式实验执行 |
| A1 | 删除第一组 9 个入口及其两个专属空回调 | agent runtime/session、competition store、Ops tools、Pentest/STATE、后处理回归 | 至少减少 60 行定义区；现用接口与输出保持一致 |
| A2 | 清除无消费者再导出；分开收敛 recall/ops 兼容导入 | 独立进程导入、打包冒烟、workflow、memory layering、Member 测试 | 每个真实定义只保留必要导入入口；记录所有兼容变化 |
| A3 | 删除 `SessionWatchdog` 包装类 | 阈值规则、运行中 job 豁免、实际 recovery/API 效果 | 删除未接入对象；保留告警、取消与接管行为 |
| A4 | 删除/归档未接入的 `SharedWorkspace` 实现 | PostgreSQL restart/store、实际 sandbox 文件共享、协作与恢复 E2E | 减少第二套实现；保留历史数据可读、产物可用、恢复一致 |
| A5 | 消除旧工具 schema 的完整构造 | native tool call、正常动作、旧名称及嵌套 args、lease/flag 副作用 | 保持工具调用结果；减少重复 schema 和无用构造 |
| A6 | 合并实例分配与清理两个 Mixin | 分配、续期、停止重试、deadline、park、restart、run drain | Mixin 9→8；代码导航改善且锁、资源生命周期不变 |
| 合并验收 | 仅合并已通过的候选 | 全量隔离 PostgreSQL、Docker/原生 E2E、前端检查、覆盖率、wheel | 无新增失败、无关键行为差异、不降低现有覆盖率门槛 |

行为对比使用固定 fixture 输入、相同配置与初始数据，对齐稳定的结果、事件顺序、提交状态、席位释放和产物内容；时间戳/随机 ID 只作为明确列出的非确定性字段处理。回退后使用相同输入复验，恢复文件哈希必须匹配 B0。

每组记录净行数、模块/类数、导入入口数、测试差异和行为差异。Mixin 组另记录阅读同一条实例生命周期需要跨越的文件与共享属性；不靠主观的“看起来更干净”判定。

不要用删除有意义的业务测试来制造通过率；只随删除接口移除或改写它自身的契约测试。没有真实模型对照运行时，不宣称解题成功率、token 成本或延迟提升。

执行时从当前工作区保存所涉文件的原始字节，在独立副本应用 patch，提供修改文件、可重放 diff、验证记录及可执行回退。工作区已有大量未提交修改，不能用 `git restore` 或按 HEAD 重置代替本次实验回退。

## 本轮实际验证与证据

针对性测试命令：

```powershell
python -m pytest -q tests/test_capability_boundaries.py tests/test_member_edges.py tests/test_streaming_mock.py tests/test_agent_watchdog.py tests/test_pentest_diamond.py tests/test_memory_layering.py tests/test_coverage_gate.py --timeout=30 --junitxml=data/exports/code-ablation-20261123/baseline-targeted.xml
```

stdout 最终行：`72 passed, 6 skipped in 5.32s`；stderr 为空；退出码 0。6 项跳过均位于 `test_pentest_diamond.py`，原因是缺少原生 PostgreSQL 或 `IPC_TEST_DATABASE_URL`。不能将本轮结果表述为全量通过，历史文档中的全量结果也不是当前消融候选的实测结果。

静态检查命令：

```powershell
python -m ruff check backend scripts --select F401,F811,F841 --output-format json
```

stdout：`[]`；stderr 为空；退出码 0。此结果仅覆盖列出的三项规则。

原始证据位于 `data/exports/code-ablation-20261123/`：

- `static-scan.json`：文件规模、定义、AST 引用及初始候选。
- `symbol-reference-evidence.json`：重点符号全文命中的文件、行号与原文。
- `reexport-audit.json`：四入口导出的自身引用和消费者候选。
- `baseline-targeted.json`、`baseline-targeted.xml`、对应 stdout/stderr 文件：原始命令及测试输出。
- `ruff-unused.json`、`ruff-unused.stderr.txt`：检查输出。
- `source-hashes-before.json`、`source-hashes-after.json`：源文件内容哈希。
- `git-status-before.txt`、`audit-verification.json`：工作区起始状态及最终核验。

## 文档核对与范围限制

本轮枚举根目录、全部 5 份 `docs/*.md`，核对 README、平台 README、平台约束与 TSecBench 操作说明；既有文件均未编辑。新增本清单保存发现和后续实验边界。

另发现两处断链：`docs/ctf-mode.md` 指向不存在的 `tsecbench-modes.md`；`docs/plan-vii-x.md` 指向不存在的根目录 `plan.md`。应在后续文档整理中替换为实际有效的说明，不能据此推断对应功能已经废弃。

本轮未删除代码、未做数据库 schema 变更、未运行真实模型评测，也未完成前端死代码证明。已经完成的是候选整理和当前状态的有限基线验证；A1–A6 的等价性、性能与回退结果仍需实际实验。

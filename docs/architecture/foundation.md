# 任务引擎：契约 / 观测 / 判断

> 范围：`backend/foundation/` 及其在调度、成员执行、平台判题、渗透记录链路上的接线点。
> 迁移入口：`backend/persistence/migrations/versions/20261212_0024_foundation.py:21`；表定义：`backend/foundation/schema.py:3`。
> 术语：单个验收项的判定结果是 `supported`（证据已足够）/ `contradicted`（存在反证）/ `insufficient`（证据不足）/ `not_applicable`（非必需项不适用）；把项目写成 `solved` 或 `completed` 称为“结案”。

## 1. 为什么替换黑板

### 1.1 旧控制循环：记录与证明混在一起

Cairn 式黑板用 Fact、Intent 和 goal 边描述工作：Fact 是成员写入的自由文本，Intent 以 Fact 为起点、以 Fact 或 goal 为终点；成员 `conclude` 时落一条 Fact 并把 Intent 收口（legacy 分支见 `backend/members/execution/graph_actions.py:189`）。完成判定则依赖单条 goal 边：

- `verify_flag` 在 legacy 项目上要求存在 `to_fact_id='goal'` 的 Intent（`backend/core/ipc.py:97`-`106`）。
- `accept_verified_flag` 在 legacy 项目上同样拒绝没有 goal 边的 flag 提交（`backend/core/ipc.py:124`-`131`）。
- 本地最终化在验证失败时直接把项目置为 `failed`（`backend/core/orchestration/completion.py:107`-`120`）。

这带来四个问题：

1. **“记录过”被当成“足以证明”**。Fact 一旦写入，后续规划就把它当作共享的已成立内容；系统没有“原始观测—解释—证明”的分层，也没有逐项证据强度。
2. **完成判定耦合 goal 边**。一条边同时承担“做到哪一步”和“可以结案”两种含义；多个验收要求、部分成立、明确反证都无法在图上表达。
3. **写者与判定者不分**。成员写 Fact、收口 Intent，完成门再从同一张图读数；当需要表达“某条声明证据不足”或“某个候选被平台拒绝但不足以否定题目”时，旧模型没有落点。
4. **失败与完成是二值的**。本地验证失败即 `failed`，而不是“这个验收项还缺什么证据”。

### 1.2 新模型的分工

- **契约**回答“什么算完成”。建题时固定目标、范围、策略、预算、停止条件和验收项；成员不能增删改。
- **观测**回答“实际发生了什么”。成员动作、平台回执、渗透域记录只以带出处、摘要和时间的追加记录进入系统。
- **判断**回答“现在能证明到哪一步”。纯函数按验收项重算，给出结果、引用和缺口；只有判断门能把项目结案。
- **工作单元**回答“下一步谁做什么”。为未满足的必需项排队，按租约派给成员；成员做完只写观测，不写“已通过”。

一句话：**成员声明不是证明，工作完成不是验收项通过，观测数量不是完成度**。

## 2. 三层数据模型

### 2.1 总览

| 层 | 表 | 内容 | 写入者 | 不可变性与生命周期 |
| --- | --- | --- | --- | --- |
| 契约 | `foundation_contracts`、`foundation_items` | 版本化的目标/范围/策略/权限/预算/停止条件，以及验收项（kind、required、target、criteria） | 建题时的 operator（`backend/blackboard/graph_store.py:186`）；渗透新增目标（`backend/foundation/pentest_bridge.py:13`） | 契约行只增不改，新版本追加；验收项在同一版本内只追加，不更新、不删除 |
| 观测 | `foundation_observations` | 事件类型、来源、关联验收项、条件、产物引用、摘要、payload、发生时间、去重键 | 成员动作、平台回执/拒绝、flag 接受、渗透桥（见 2.3） | 只追加；`(project_id, dedupe_key)` 唯一；没有 UPDATE/DELETE 路径 |
| 判断 | `foundation_judgments` | 每个验收项的结果、证据引用、缺口、水印、契约版本 | 只有 `controller.recompute` 经 `evaluator.evaluate` 写入 | 派生且可覆盖；每个 `(project_id, item_key)` 只保留最新判断，不保存历史 |
| 工作（辅助） | `foundation_work` | 验收项、类型、状态、问题、交付说明、预算、成员、租约、尝试次数 | `controller.ensure_work`、调度与成员租约函数 | 状态机 `open → claimed → done/dropped`；租约过期回到 `open`；不是真值层 |

数据库同时给 `projects` 增加两列：`engine` 选择任务引擎，`verdict` 保存最近一次总体判定（`backend/foundation/schema.py:90`-`91`）。三层之外还有工作队列，它只影响“下一步做什么”，不参与“是否证明”。

### 2.2 契约层

契约（`backend/foundation/models.py:50`）包含 `project_id`、`version`、`objective`、`scope`、`policy`、`permissions`、`budget`、`stop_conditions`、`created_by`、`change_reason`、`created_at`。验收项（`backend/foundation/models.py:65`）包含 `key`、`kind`、`required`、`target`、`criteria`，并绑定到创建它的 `contract_version`。

- **版本化**：`create_contract` 取当前最大版本加一，写入新契约和该版本的验收项，并把项目 `engine` 置为 `foundation`（`backend/foundation/store.py:110`）。`current_contract` 只读最新版本（`backend/foundation/store.py:186`）。没有修改或删除契约/验收项的持久化函数。
- **验收项追加**：`add_item` 以 `(project_id, contract_version, item_key)` 幂等插入（`backend/foundation/store.py:204`），供渗透新增目标使用；同一版本内可以追加，不能缩小。
- **默认生成**：`flag_items` 生成一个 key 为 `flag` 的必需项，`policy == 'platform_flags'` 时 `criteria.mode` 为 `platform`，否则为 `local`，平台项目还会记录 `external_id`（`backend/foundation/contracts.py:17`）。`goal_items` 为每个非空目标描述生成 `goal:<sha1 前 12 位>` 的必需项，重复描述会合并（`backend/foundation/contracts.py:30`、`item_key_for_goal` 在 `:12`）。
- **kind 与 policy**：CTF 项目生成 flag 项；带 `Setup` 的渗透项目从 `setup.goals or [goal]` 生成 goal 项（`backend/blackboard/graph_store.py:177`-`194`）。`objective` 类型在判定器中存在，但默认契约生成器不产生该类型（见第 8 节）。
- **固定性**：成员上下文明确写着不能改变或缩小验收项、不能宣布项目通过（`backend/foundation/context.py:12`；成员任务契约见 `backend/members/execution/context.py:28`）。

### 2.3 观测层

观测（`backend/foundation/models.py:77`）字段包括：`kind`、`source_kind`、`source_ref`、`item_key`、`contract_version`、`condition`、`artifact_ref`、`digest`、`payload`、`observed_at`；`id` 由数据库自增，`ref` 为 `<kind>/<id>`（`backend/foundation/models.py:92`-`93`）。写入入口是 `store.record`（`backend/foundation/store.py:241`）：

- **去重追加**：`_dedupe` 对 `[kind, source_ref, item_key, payload, artifact_ref]` 做规范 JSON 的 SHA-256；或由调用方给 `dedupe_key`。表上的 `(project_id, dedupe_key)` 唯一约束使重复事件 `ON CONFLICT DO NOTHING`，返回 `None`。
- **出处**：`source_kind` 区分 `tool` / `member` / `platform` / `operator` / `runtime`（`backend/foundation/models.py:34`-`38`）；`source_ref` 记录成员名、平台名、receipt id 等；`artifact_ref` 指向证据产物；`digest` 记录候选 flag 或证据摘要。
- **关联项**：flag 观测通过 `_flag_item_key` 关联当前契约里的 flag 项（`backend/foundation/ledger.py:36`）；goal 证明关联 goal 项 key；证据与发现观测不设置 `item_key`，goal 判定会回看项目全部观测。
- **代际**：goal 项的证明、证据和发现可以在 payload 里带 `generation`；判定用它识别旧实例留下的记录。

当前由生产代码写入的观测类型：

| kind | 写入点 | 用途 |
| --- | --- | --- |
| `flag_accepted` | `accept_verified_flag`（`backend/core/ipc.py:152`） | 本地接受或平台确认后的最终接受；本地 flag 项唯一能支持判定的观测 |
| `flag_rejected` | 平台判题拒绝（`backend/core/orchestration/completion.py:329`） | 记录候选被拒，以及该候选是否等于项目已记录的 flag（`matches_project`） |
| `platform_receipt` | 平台判题回执（`backend/core/orchestration/completion.py:319`）、比赛判题正确收尾（`backend/competition/services/submissions.py:212`） | 记录 `status` 与 `complete`；平台 flag 项的证明依据 |
| `member_claim` | 成员 `fact` / `conclude` / `flag` 动作（`backend/members/execution/dispatch.py:445`、`backend/members/execution/graph_actions.py:194`、`:240`） | 记录成员声明或结论文本；只进入上下文与溯源，不参与判定 |
| `work_proposal` | 成员 `intent` 动作（`backend/members/execution/graph_actions.py:45`） | 记录方向提案；不会创建 Intent 或工作单元，不参与判定 |
| `goal_proven`、`evidence_recorded`、`finding_recorded`、`finding_rejected` | 渗透桥（`backend/foundation/pentest_bridge.py:41`、`:53`、`:72`；桥入口在 `backend/pentest/store.py:182`，调用点在 `:213`、`:233`/`:243`、`:254`/`:266`、`:275`） | goal 项的证明、证据、发现和独立复核拒绝 |

以下类型已在 `ledger` 或 `models` 中定义，但当前没有生产调用方，文档不把它们当作现有能力：

- `flag_candidate`：`ledger.flag_candidate`（`backend/foundation/ledger.py:45`）没有调用方；平台题/比赛题的候选 flag 在判题前保存在 `flag_submissions`，平台判定后才落 `platform_receipt` 或 `flag_rejected`；本地题则在接受时直接写 `flag_accepted`。
- `operator_verdict`：`ledger.operator_verdict`（`backend/foundation/ledger.py:182`）没有调用方；`objective` 项当前也不由默认契约生成。
- `contract_revised`、`run_started`、`run_result`：仅常量定义（`backend/foundation/models.py:30`-`32`），没有写入方。

观测一旦写入不可修改；后续事实变化只能追加新观测。`member_claim` 与 `work_proposal` 是成员侧的叙述，判定器从不读取它们作为支持或反证。

### 2.4 判断层

判断（`backend/foundation/models.py:97`）只有五个字段：`item_key`、`result`、`refs`、`gaps`、`watermark`。`refs` 是该结果引用的观测（形如 `flag_accepted/12`），`gaps` 是缺口或反证原因的短标签，`watermark` 是该验收项相关观测的最大 id。

- **只保留最新判断**：`save_judgments` 以 `(project_id, item_key)` 为键 upsert（`backend/foundation/store.py:299`），每次重算覆盖上一次结果。
- **每次全量重算**：`evaluate` 遍历当前契约的全部验收项，从观测中按 `item_key` 分组；目前不用 watermark 做增量跳过。
- **结果的含义**：`supported` 表示当前证据足以证明该项；`contradicted` 表示存在明确反证；`insufficient` 表示证据不足或存在未解释的缺口；`not_applicable` 只用于非必需项。
- **非必需项**：判定结果不是 `contradicted` 时统一改写为 `not_applicable`，并保留引用与缺口（`backend/foundation/evaluator.py:198`-`206`）。
- **未知 kind**：返回 `insufficient`，gap 为 `unknown_item_kind`；没有必需项时追加一条 `required_items` 的 `insufficient` 判断（`backend/foundation/evaluator.py:207`-`208`）。
- **总体判定**：`aggregate` 只统计必需项，`contradicted` 优先于 `insufficient`，全为 `supported` 才返回 `supported`（`backend/foundation/evaluator.py:212`-`224`）。

## 3. 控制循环

```text
建契约（engine=foundation）
        │
        ▼
① 判定：recompute → evaluate → save_judgments + projects.verdict
        │
        ▼
② 排工作：ensure_work，为每个未 supported 的必需项建工作单元
        │
        ▼
③ 派发：回收过期租约 → 取 open work → 占用成员席位
        │
        ▼
④ 执行：claim/adopt 租约 → 成员上下文 → 工具动作
        │
        ▼
⑤ 记录观测：ledger 追加（去重）
        │
        ▼
⑥ 重算：平台回执/接受/拒绝、渗透域写入、成员上下文、
         API 读取、调度 tick 都会触发 recompute
        │
        ├─ 仍有未 supported 的必需项 → 回到 ②
        └─ 全部必需项 supported → ⑦ 结案 close() → solved/completed
```

各步的落点：

1. **建契约**：`graph_store.create_project(engine='foundation')` 写入契约和验收项，不写 origin/goal Fact（`backend/blackboard/graph_store.py:142`、`:177`-`194`）。
2. **判定**：`controller.recompute` 读最新契约和全部观测，调用纯函数 `evaluate`，把逐项判断 upsert 到 `foundation_judgments`，并把总体结果写回 `projects.verdict`（`backend/foundation/controller.py:11`-`34`）。
3. **排工作**：`controller.ensure_work` 遍历未 supported 的必需项（包括 `contradicted` 与 `insufficient`），每项最多保留一个 `open` 或 `claimed` 工作单元（`backend/foundation/controller.py:37`-`53`；唯一索引见 `backend/foundation/schema.py:86`）。
4. **派发**：调度 tick 或项目启动进入 `_dispatch_foundation`；先 `expire_work` 回收过期租约，再 `settle`（判 + 排队），若已 `supported` 直接尝试结案；否则把 `open_work` 派给空闲成员（`backend/core/orchestration/dispatch.py:320`-`372`）。派发时由 `_record_member_assignment` 用 `claim_work` 取得租约（`backend/core/orchestration/members.py:549`-`567`），成员进程用 `adopt_work`/`claim_work` 接管（`backend/members/execution/progress.py:30`-`52`）。
5. **记录观测**：成员动作只调用 ledger：`intent` 写 `work_proposal`，`fact`/`conclude`/`flag` 写 `member_claim`，flag 提交走 `submit_flag_candidate` 并在接受时写 `flag_accepted`；平台判题写 `platform_receipt` 与 `flag_rejected`；渗透域写入经桥写证据、发现和目标证明。
6. **重算**：判定会在这些位置被刷新：flag 接受（`backend/core/ipc.py:148`-`172`）、平台回执/拒绝（`backend/core/orchestration/completion.py:302`-`338`）、渗透目标新增/证明（`backend/pentest/store.py:188`-`191`、`:275`-`279`）、成员每轮上下文（`backend/members/execution/context.py:455`-`467`）、调度 tick（`backend/core/orchestration/dispatch.py:328`-`329`）、项目详情与复盘读取（`backend/api/project.py:70`-`80`、`backend/api/graph.py:66`-`104`）、结案检查（`backend/foundation/completion.py:12`）。
7. **结案**：只有 `close` 能写 `solved` / `completed`（见第 5 节）；调度侧 `_close_foundation` 记录 `foundation_closed`、设置运行时阶段、停止项目并触发后处理（`backend/core/orchestration/dispatch.py:295`-`318`）。

循环有两个不变量：**观测不写契约，判断不写观测**。工作单元只是调度状态；`status='done'` 的工作不代表对应验收项已被证明，下一轮 `settle` 仍会判。

## 4. 判定规则

### 4.1 结果与总体判定

| 结果 | 含义 | 对结案的影响 |
| --- | --- | --- |
| `supported` | 当前观测足以证明该项 | 参与“全部必需项通过” |
| `contradicted` | 存在与该项冲突的明确记录 | 否决结案 |
| `insufficient` | 证据不足、存在未解释的缺口，或只有部分记录 | 否决结案 |
| `not_applicable` | 非必需项不适用 | 不参与总体判定 |

`aggregate` 的顺序是：任一必需项 `contradicted` → 总体 `contradicted`；否则任一必需项缺失或不是 `supported` → `insufficient`；否则 `supported`（`backend/foundation/evaluator.py:212`-`224`）。没有必需项时总体为 `insufficient`。非必需项即使被反证，也不会阻止结案，因为 `aggregate` 只检查必需项。

### 4.2 按验收项类型

| kind | 支持（supported） | 反证（contradicted） | 证据不足（insufficient，gaps） |
| --- | --- | --- | --- |
| `flag`（本地） | 至少一条 `flag_accepted` 观测（`backend/foundation/evaluator.py:38`-`41`） | 无；本地拒绝候选不构成反证 | 无接受观测时为 `missing_local_confirmation`；若只有被拒绝的候选，追加 `rejected_candidates_only`（`:42`-`47`） |
| `flag`（平台） | 至少一条 `status='correct'` 且 `complete=true` 的 `platform_receipt`；`flag_accepted` 只作为附带引用（`:48`-`54`） | 没有 complete 回执，且存在 `matches_project=true` 的 `flag_rejected` → `matching_rejection`（`:55`-`62`） | `correct` 但 `complete=false` → `partial_receipt`；其余 → `missing_matching_platform_receipt`（`:63`-`77`） |
| `goal` | 最新一条 `goal_proven` 的 evidence 均能对应到带 digest 的 `evidence_recorded`；findings 非空且状态均为 `confirmed`；没有代际冲突（`backend/foundation/evaluator.py:80`-`146`） | 证明列出的某个 finding 存在同 key 的 `finding_rejected`，且代际一致 → `finding_rejected`（`:132`-`143`） | 无证明 → `missing_goal_proof`；证据无对应记录或没有 digest → `missing_evidence_record`；无发现 → `missing_finding`；发现未确认 → `finding_not_confirmed`；代际不一致 → `generation_mismatch` |
| `objective` | 最新 `operator_verdict.accepted=true`（`backend/foundation/evaluator.py:149`-`162`） | `accepted=false` → `operator_rejected` | 无裁决 → `missing_operator_verdict`；当前默认契约不生成该类型，也没有调用 `operator_verdict` 的生产入口 |

补充：goal 判定只看最新一条 `goal_proven`；更早的证明不会用来补足缺失的证据或发现。证据与发现观测没有 `item_key`，判定时会从项目全部观测里按 `payload.key` 查找。

### 4.3 交叉规则

- **缺失不是反证**：没有观测只产生 `insufficient` 和缺口标签，不会产生 `contradicted`。只有显式的冲突记录（平台 `matches_project=true` 的拒绝、同代际的复核拒绝、`objective` 的人工否决分支）才反证。
- **拒绝与接受不误算冲突**：本地模式下被拒绝的候选只作为“还没有确认”的缺口，不会把 flag 项判为反证；平台模式下拒绝必须 `matches_project=true` 才算冲突。若同时存在 `complete=true` 的 correct 回执与旧的匹配拒绝，判定先检查 complete 回执，结果为 `supported`。
- **代际不一致降级**：证明里的 `generation` 与证据/发现/拒绝的 `generation` 不一致时，只记 `generation_mismatch` 并把结果降为 `insufficient`；旧实例留下的拒绝不能反证当前实例的证明。
- **只认最新证明**：goal 的证据和发现取自最新 `goal_proven`；后续重提证明会替换判定依据，而不是累加。
- **成员声明不算证据**：`member_claim`、`work_proposal` 不参与任何 kind 的判定；它们只出现在成员上下文和复盘事件里。
- **非必需项**：结果强制为 `not_applicable`（除非本身被反证）；总体判定忽略它们。未知 kind 或没有必需项时总体为 `insufficient`。

## 5. 完成语义

### 5.1 结案门

`completion.close` 是 foundation 模块内唯一把项目写成 `solved` / `completed` 的地方（`backend/foundation/completion.py:12`）。它先重算，再按以下顺序判断：

| 条件 | 返回 |
| --- | --- |
| 没有契约 | `closed=false`，`reason='no_contract'` |
| 总体判定不是 `supported` | `closed=false`，`reason='verdict_not_supported'`，附当前 `verdict` |
| 项目行不存在 | `closed=false`，`reason='project_missing'` |
| 状态已经是 `solved` / `completed` | `closed=true`，`already=true`（幂等，不重复处理后处理） |
| `contract.policy == 'goals'` | 状态写 `completed`，清空 `terminal_reason` |
| 其他策略但没有 flag | `closed=false`，`reason='flag_missing'` |
| 其他策略且有 flag | 状态写 `solved`，补 `flag_verified_at`，后处理状态置 `pending`（已完成则保持 `completed`） |

结案后入队后处理（`enqueue_postprocess`），调度侧再记录日志、设置运行时阶段、停止项目（`backend/core/orchestration/dispatch.py:295`-`318`）。flag 的本地接受路径同样会调用 `close`；如果判据尚未成立，返回 `pending_review` 而不是把项目写成 `solved`（`backend/core/ipc.py:164`-`172`）。

### 5.2 进度不等于结论

- 工作单元 `done` 只表示成员结束了这次领取；验收项是否通过由下一次判断决定。
- `member_claim` / `fact` / `conclude` 不改变任何验收项的结果；它们只让成员的工作可追溯。
- 项目的“完成度”不是工作数、观测数或成员轮数；`summary` 和成员上下文里的 `verdict` 来自判断（`backend/foundation/controller.py:72`、`backend/foundation/context.py:73`）。

### 5.3 `contradicted` 与 `insufficient` 的处置

- 两者都会让 `close` 返回 `verdict_not_supported`，项目不会被本门结案，仍按原有生命周期继续运行或等待外部停止。
- `ensure_work` 会把所有未 `supported` 的必需项重新排入工作队列（`open_required_items`，`backend/foundation/evaluator.py:236`）；因此反证或证据不足不会被“自动结案”，而是继续有工作可派。
- `insufficient` 的具体缺口写入 `foundation_judgments.gaps`，并出现在 `summary` 与成员上下文的 acceptance 列表里，供成员据此补证据。
- 反证不会被静默降级为缺口；它保留在判断里，直到新观测让该项重新可判定。

### 5.4 不自动回退、不自动撤证

观测只追加、不修改；判断会在每次重算时被覆盖。本模块没有“撤证/重新打开”的流程：已经写入 `solved` / `completed` 的项目不会被 foundation 代码改回运行态；后续即使出现反证，也只会让下一次 `close` 返回未通过，而不会回滚状态，也没有入口改变已结案结果。

## 6. 引擎切换与旧项目

### 6.1 选择方式

`projects.engine` 在迁移中默认 `legacy`（`backend/foundation/schema.py:90`）。新项目由创建入口决定：

| 创建入口 | 选引擎 | 落契约/落 Fact |
| --- | --- | --- |
| Web API `POST /projects`（`backend/api/project.py:120`-`150`） | `engine_for(config)`（`:144`） | 见下 |
| 平台导入（`backend/api/platform.py:115`） | `engine_for(config)` | 同上 |
| Ops / MCP 建题（`backend/ops/service.py:1251`、`backend/ops/ipc_mcp.py:409`） | `engine_for(config)` | 同上 |

`engine_for` 读 `runtime.foundation_enabled`（默认 `true`）；为 `true` 时新项目走 foundation，为 `false` 时继续创建 legacy 项目（`backend/foundation/runtime.py:10`-`13`、`backend/core/config.py:81`）。`foundation_member_agents` 控制单个 foundation 项目同时运行的成员数（1–2，`backend/core/config.py:82`）。

### 6.2 两条创建分支

- **foundation**：`create_project` 不写 Fact，改为创建契约：普通题目生成 flag 项，带 `Setup` 的渗透项目从目标列表生成 goal 项，然后 `create_contract` 把 `engine` 置为 `foundation`（`backend/blackboard/graph_store.py:172`-`194`）。
- **legacy**：保持原逻辑，写 `origin` / `goal` Fact（`backend/blackboard/graph_store.py:195`-`197`），由 Intent 调度和 goal 边完成判定。

foundation 项目不使用 `facts` / `intents` 表：成员的事实动作写 `member_claim` 观测，方向动作写 `work_proposal` 观测，工作通过 `foundation_work` 派发（测试 `tests/test_foundation_flow.py` 对此有断言）。

### 6.3 旧项目兼容

- **不迁移历史**：迁移 `20261212_0024` 只做结构变更（建 foundation 表、加 `projects.engine` / `projects.verdict` 列、清理一条旧的成员消息外键），不回填旧项目、不导入 Fact/Intent、不生成契约；`scripts/migrate_legacy_data.py` 也没有 foundation 分支。
- **不删表**：黑板表（`facts`、`intents`、`intent_sources` 等）继续存在；foundation 表只随项目删除级联清理。
- **不改旧判定**：legacy 项目继续走 `verify_flag`（必须有 goal 边）和 `accept_verified_flag`（同样检查 goal 边），foundation 项目才跳过 goal 边检查（`backend/core/ipc.py:84`-`106`、`109`-`131`、`:93`-`96`）。
- **只读兼容**：foundation 相关代码对 legacy 项目只读取 `projects.engine` 做分支，不写 foundation 表；legacy 项目继续由黑板引擎调度。配置注释也写明 legacy 项目保持黑板引擎并保持可读（`backend/config/config.example.yml:35`-`38`）。
- **不提供切换入口**：已有项目的 `engine` 在创建时固定，没有 API、命令或迁移把它改成另一种引擎；`foundation_enabled=false` 只影响之后新建的项目。

> 注意：`projects.engine` 是“任务引擎”；`backend/core/engine_lease.py` 里的 engine lease 是项目执行所有权，两者不是同一概念。

## 7. 文件索引与关键函数

### 7.1 `backend/foundation/`

| 文件:行 | 关键符号 | 职责 |
| --- | --- | --- |
| `backend/foundation/models.py:50` | `Contract`；`:65` `Item`；`:77` `Observation`；`:97` `Judgment`；`:106` `Work` | 数据类；结果、kind、观测类型、来源、工作状态、引擎名常量 |
| `backend/foundation/schema.py:3` | `FOUNDATION_SCHEMA` | 5 张表、索引、`projects.engine` / `projects.verdict` 兼容语句（`:89`-`94`） |
| `backend/foundation/store.py:110` | `create_contract`；`:186` `current_contract`；`:241` `record`；`:299` `save_judgments`；`:354` `ensure_work`；`:410` `claim_work`；`:431` `adopt_work`；`:445` `heartbeat_work`；`:459` `release_work`；`:471` `finish_work`；`:486` `expire_work` | 契约版本、观测去重追加、判断 upsert、工作租约与计数 |
| `backend/foundation/evaluator.py:168` | `evaluate`；`:212` `aggregate`；`:32` `_flag`；`:80` `_goal`；`:149` `_objective`；`:236` `open_required_items` | 纯函数判定与总体判定 |
| `backend/foundation/contracts.py:17` | `flag_items`；`:30` `goal_items`；`:53` `work_question`；`:12` `item_key_for_goal` | 按项目类型生成验收项和工作问题 |
| `backend/foundation/ledger.py:59` | `flag_accepted`；`:74` `flag_rejected`；`:88` `platform_receipt`；`:103` `goal_proven`；`:121` `evidence_recorded`；`:134` `finding_recorded`；`:146` `finding_rejected`；`:158` `member_claim`；`:170` `work_proposal`；`:182` `operator_verdict` | 领域事件 → 观测 |
| `backend/foundation/controller.py:11` | `recompute`；`:37` `ensure_work`；`:56` `settle`；`:67` `close_ready`；`:72` `summary` | 控制循环入口与项目摘要 |
| `backend/foundation/completion.py:12` | `close` | 唯一结案门 |
| `backend/foundation/context.py:73` | `member_view`；`:131` `planner_view`；`:67` `strip_legacy`；`:12` `RULES` | 成员上下文与规划看板；剥离黑板字段 |
| `backend/foundation/runtime.py:10` | `engine_for`；`:16` `project_engine`；`:24` `project_is_foundation`；`:98` `record_flag`；`:133` `record_platform_receipt` | 编排/API 胶水；当前生产接线主要使用 `engine_for` / `project_is_foundation` |
| `backend/foundation/pentest_bridge.py:13` | `ensure_goal_item`；`:41` `record_evidence`；`:53` `record_finding`；`:72` `record_proof` | 渗透域记录 → 验收项/观测 |

### 7.2 接线点

| 位置 | 关键符号 | 作用 |
| --- | --- | --- |
| `backend/blackboard/graph_store.py:142` | `create_project`；`:172` 引擎分支；`:186` 建契约 | 建题分流：foundation 写契约，legacy 写 Fact |
| `backend/api/project.py:70` | `_foundation_payload`；`:120` `create_project`；`:150`/`:192` 详情附加 | 建题响应与项目详情的只读投影（会触发重算） |
| `backend/api/graph.py:66` | `_foundation_review` | 终态项目复盘：判断 → checks，观测 → events |
| `backend/core/orchestration/dispatch.py:320` | `_dispatch_foundation`；`:295` `_close_foundation`；`:328`-`329` 回收租约并 settle | 调度：结案检查、工作回收与派发 |
| `backend/core/orchestration/completion.py:67` | `_finalize_foundation`；`:302` `_record_platform_observation`；`:319` 回执；`:329` 拒绝 | 平台判题观测与完成中枢接线 |
| `backend/core/orchestration/members.py:549` | `_record_member_assignment`；`:559` `claim_work`；`:607` `_release_member_assignment`；`:622` `release_work` | 成员席位 ↔ 工作租约 |
| `backend/core/orchestration/projects.py:275` | foundation 启动分支；`:446` 恢复分支 | 启动/恢复走工作派发 |
| `backend/core/orchestration/pentest.py:291` | `_foundation_open_work`；`:771` `_resolve_foundation_work`；`:935` `_pentest_bootstrap_fallback` | 渗透调度按 `foundation_work` 派发 |
| `backend/competition/services/scheduling.py:421` | `_foundation_work_for`；`:454`/`:550` 席位取工作 | 比赛席位 ↔ 工作 |
| `backend/competition/services/submissions.py:208` | foundation 分支；`:212` correct 回执；`:239` 接受 flag | 比赛平台判题 → 观测 → 结案 |
| `backend/core/ipc.py:84` | `verify_flag`；`:109` `accept_verified_flag`；`:252` `submit_flag_candidate` | flag 兼容层：legacy 看 goal 边，foundation 看判断门 |
| `backend/members/execution/graph_actions.py:39` | `_declare_intent`；`:45` 提案；`:189` `_conclude_with_description`；`:194` 声明；`:234` `_raise_flag`；`:240` 声明 | 成员动作 → 观测/结束工作 |
| `backend/members/execution/dispatch.py:426` | `fact` 动作；`:445` 声明；`:498` `intent` 动作 | 成员工具面：声明/提案不写黑板 |
| `backend/members/execution/progress.py:30` | `_claim`；`:35` adopt/claim；`:69` `_heartbeat`；`:81` 续租；`:117` `_release`；`:120` 释放 | 执行期间的工作租约 |
| `backend/members/execution/context.py:28` | `FOUNDATION_TASK_CONTRACT`；`:455` 构建 foundation 视图；`:558` 注入 | 成员轮次上下文 |
| `backend/pentest/store.py:182` | `_foundation_bridge`；`:188` `_foundation_recompute`；`:275` `record_proof`；`:279` `foundation_close` | 渗透域写入后镜像观测并结案 |
| `backend/blackboard/models.py:122` | `ProjectDetail.foundation` | API 投影字段 |
| `backend/core/config.py:81` | `foundation_enabled`；`:82` `foundation_member_agents` | 新项目引擎与并发成员数 |
| `backend/persistence/schema.py:367` | `*FOUNDATION_SCHEMA` | 启动时建表 |
| `backend/persistence/migrations/versions/20261212_0024_foundation.py:21` | `upgrade` | 迁移入口（`:22` 执行兼容语句与建表） |
| `backend/api/platform.py:115`、`backend/ops/service.py:1251`、`backend/ops/ipc_mcp.py:409` | `engine_for(...)` | 其他建题入口 |

相关测试：`tests/test_foundation_evaluator.py`（判定规则）、`tests/test_foundation_store.py`（版本、去重、租约）、`tests/test_foundation_flow.py`（从建题到判断结案的完整流程，并断言 foundation 项目不写 Fact/Intent）。

## 8. 当前边界

以下内容在代码中已有定义但尚未接线，或明确不存在，避免按“已实现”理解：

- `planner_view` 已实现但没有调用方（`backend/foundation/context.py:131`）。
- `flag_candidate`、`operator_verdict` 只有 ledger helper，没有生产调用方；`contract_revised`、`run_started`、`run_result` 只有常量。
- 默认契约只生成 `flag` 与 `goal` 项；`objective` 类型只有判定分支，且没有生成入口。
- 契约版本化机制存在，但当前只在建项目时创建 v1；没有改契约/撤项入口，渗透新增目标走 `add_item` 追加。
- 工作单元类型目前只有 `investigate`，`delivery` 只带验收项 key 和 kind。
- `backend/foundation/runtime.py` 除 `engine_for` / `project_engine` / `project_is_foundation` 外的封装函数（`bootstrap`、`judge`、`member_context`、`project_summary`、工作租约包装、`record_flag`、`record_platform_receipt`、`supported`）目前没有生产调用方；生产路径直接调用 store/controller/ledger。
- 没有自动撤证、自动重新打开或状态回滚；没有历史数据迁移；没有把 legacy 项目转成 foundation 项目的入口。

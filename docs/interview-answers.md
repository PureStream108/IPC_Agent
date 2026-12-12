# 面试问答稿（按录音时间轴）

> 用法：每题先给一句"结论"，再给"依据"（能指到代码/文档的写 `path:line`），最后给"追问怎么接"。
> 标注约定：**【代码可证】** = 仓库里能直接指出来；**【观察】** = 我在跑的时候看到、但没有代码证据；**【推断】** = 我的分析，面试时要说明是推断。
> 全文对应仓库：`IPC_CTFAgent`（README 与 `docs/` 为准，代码行号以当前 HEAD 计）。

---

## 0. 先修正三个会被追问穿的口径

这三处如果不改，后面所有回答都会被拖进"你到底懂不懂自己在测什么"的怀疑里。

| 现场说法 | 问题 | 应该怎么说 |
| --- | --- | --- |
| "3 小时完成率 97%" | 平台没有"3 小时"这个口径。平台是**每题 5 小时 deadline，从第一次 assignment 起算**；3 小时是本地 run 的观察窗口 | "97% 是我那一轮 run 的结果，口径是完成的题数 / 导入的题数；3 小时是我本地 run 的窗口，平台的题窗是每题 5 小时，两者不是一回事" |
| "平台给有效做题时间" | 平台只给 deadline 和判题，不给"有效做题时间"这种统计 | "有效时间是我们自己从 attempt 记录里算的占用时长，用来做调度，不是平台评分口径" |
| "两个 Agent 各干各的、没共享" | 会被理解成"CTF Agent 和渗透 Agent 两个进程" | "是同一道题里的 primary + helper 两个 Member 席位，各自独立会话，共享黑板和消息队列；不共享的是各自的聊天历史" |

依据：`backend/platform/tsecbench/defaults.py:71-74`（"five hour deadline anchored at the first assignment; parking closes the box"）、`backend/platform/tsecbench/defaults.py:85-87`（"The task window belongs to the platform, not to a local constant"）、`backend/competition/policy.py:9`（`CHALLENGE_DURATION = timedelta(hours=5)`）。

---

## 一、CTF Agent 与渗透 Agent（06:46–13:41）

### Q1（06:46）CTF Agent 是干什么的？

**结论**：它不是一个"会打 CTF 的模型"，而是一套把"平台—题目容器—多个模型席位—判题—复盘"闭环起来的 harness。人只做两件事：建 run、确认 workflow；之后拉题、派席、判题、续解、回收全是自动的。

**依据【代码可证】**：
- 唯一执行路径是 `CompetitionRun`，本地单题在第一次 Start 时被包装成 one-challenge run，和远程比赛共用同一套调度、席位、提交账本（`docs/ctf-mode.md:1-14`）。
- 平台差异封在 adapter 里：GZCTF / TSecBench / ret2shell / ichunqiu（`backend/platform/`）。TSecBench 的 token、网关、5 小时题窗、多 flag 计数都在 `backend/platform/tsecbench/`。
- 题目容器：默认每题一个 Docker 容器（`backend/sandbox/task_sandbox.py`），工具按分类注册（web/pwn/reverse/crypto/misc…，`backend/tools/`），缺工具可以自己装（README:47-71）。
- 题内分工：Diamond 把题拆成 Intent，Member 领 Intent 干活，事实/检查点写回共享黑板（`backend/core/diamond.py`、`backend/members/base_member.py`）。
- 判题闭环：只有平台判 `correct` 且全部 flag 完成才进 `solved`；多 flag 题继续解剩余 flag（README:134，`docs/pentest.md:193`）。
- 后处理与结果分离：WP / Memory / 归档失败不会回滚已确认的解题结果（README:84）。

**追问怎么接**：如果问"那模型在里面占多少"，答：模型只负责"下一步做什么"，其余（容器、工具、判题、预算、恢复）都是工程；我们换模型不改架构，改的是每步决策质量。

### Q2（07:24）CTF Agent 和渗透 Agent，这两个的区别是什么？

**结论**：同一套 Agent 运行时，两套**完成语义**和**调度语义**。CTF 的完成是"平台判 flag 正确"，渗透的完成是"每个目标都有真实证据证明"。这一个差别往下推，派发、产物、动作集、约束全都不同。

| 维度 | CTF 路径 | 渗透路径 |
| --- | --- | --- |
| 驱动 | Workflow 确认 → `CompetitionRun`，每 tick 同步题目、派席、判题、对账 | Diamond 的 LLM 规划轮：board 变化边沿触发 + 30s 去抖 + 600s 心跳 |
| 调度依据 | 价值密度（分数 / 预期分钟）+ 难度 + 阶段（sweep / assault）；时间片 park 已删除，改为 `graph_idle` 判死 | Diamond 规划轮读 Board（目标 / 工作项 / 意图 / 派发）+ 每项目最多 3 席；10/25/40 阶梯降为兜底 |
| 协作产物 | 事实、`competition_messages`（sequence + 游标）、提交记录、WP | 目标、资产、覆盖、发现、证据（含 SHA-256） |
| 结束条件 | 平台判 `correct` 且全 flag → `solved` | 所有目标都有证据 → `completed` |
| 动作集 | 派 primary / helper、park、买提示、提交、对账、WP | `add_goal` / `plan_work` / `add_intent` / `dispatch_member` / `stop_member`；兜底阶梯保留 `spawn` / `help` / `upgrade` / `park` / `reopen` / `verify` / `close` |
| 硬约束 | 平台只读、题目授权范围；提交只走平台适配器 | `never_block` 三行禁令 + `denylist`，命中即终止该 Member |

**依据【代码可证】**：README:127-134 的对照表；`backend/competition/services/scheduling.py`（value density 派席）；`backend/core/diamond_planner.py`（LLM 规划轮 + JSON 动作）；`backend/core/orchestration/pentest.py`（派发服务与 3 席上限）；`backend/pentest/diamond_policy.py`（兜底阶梯）；`backend/pentest/guard.py`（never_block / denylist）。

**追问怎么接**：不要说"一个是打 CTF 的、一个是打渗透的"，那是同义反复；要说"差别在**成功怎么判定**，判定方式决定了调度和产物"。

### Q3（09:18）渗透有规划、有派发，对吧？

**结论**：有，而且现在是**模型驱动的规划**：Diamond 每轮读一次 Board、调一次模型，产出目标 / 工作项 / 意图 / 派发决定；不是开局生成全局计划表，也不是纯规则。

**依据【代码可证】**：
- 规划轮在 `backend/core/diamond_planner.py`：board 快照 → 模型返回严格 JSON 动作 → `PentestHooks` 校验后落库（`backend/pentest/diamond_actions.py`）。动作是 `add_goal` / `plan_work` / `add_intent` / `dispatch_member` / `stop_member`，每轮最多 12 条。
- 触发与 ARTEX planner 对齐：board 变化边沿触发 + 30s 去抖 + 600s 心跳兜底；目标未达且没有在跑意图时必须出计划（硬底线；`backend/core/orchestration/pentest.py`）。
- 每项目最多 3 席（`runtime.max_members_per_project`）；**派发也归 Diamond**，三个入口共用同一服务：`dispatch_member` 动作 / `POST /projects/{id}/pentest/dispatch` / `ipc dispatch`。
- Member 不再规划：`pentest_plan_work` 已从成员工具面移除，store 也拒绝成员身份的 work 写入；成员只执行被派发的 intent 并回写证据。
- 兜底：模型未配置或连续失败 3 次进入 600s 兜底窗口，回到 10/25/40 阶梯 + `spawn`/`help`/`upgrade`/`verify`；方法召回仍由 `plan_next` 在这条路径上提供"待验证假设"（`backend/memory/recall.py`）。

**追问怎么接**：如果问"为什么不一次性规划完"，答：渗透的后续动作依赖前一步的真实产出（端口、版本、凭据），开局计划一定是猜的；我们让计划随证据增量生长，代价是全局最优性差，而且每轮规划有 token 成本——用去抖和心跳把它压住。

### Q4（09:31）你这么区分，主要目的是什么？

**结论**：三个目的，按重要性排：**完成可判定** > **调度可比较** > **风险可约束**。

1. **完成可判定**：CTF 有平台判题这个 ground truth，渗透没有，只能用"证据链"替代（`docs/pentest.md:21`，证据按原始字节算 SHA-256、不可变归档）。判定方式不同，就不能用同一套"结束条件"。
2. **调度可比较**：CTF 题目有 score 和 difficulty，可以算"分数 / 预期分钟"；渗透没有分数，只能按阶梯（10/25/40 分钟）和容量做时间片。硬把两者塞进一个队列，会让"高分的简单题"永远压住"没分数的渗透目标"。
3. **风险可约束**：CTF 只允许读平台、提交走 adapter；渗透要主动打目标，必须有 `never_block` + `denylist`，命中即终止该 Member（`docs/pentest.md:137-147`）。风险等级不同，权限模型就不能共用。

**追问怎么接**：补一句"共同点"——底层是同一个 `AgentRuntime`、同一个沙箱、同一套消息与 Postgres，所以我们不是在维护两个产品，是在一个内核上挂两套策略。

### Q5（10:12）长会话就能保证快速打通吗？为什么？TSecBench 也有长程任务，一个会话里不会有干扰信息吗？"在一个会话"是打 CTF 的核心吗？

**结论**：不保证，而且"长会话"不是我们的设计目标，它只是**副作用**。真正的加速来自"事实落库 + 换人可续 + 判题即时反馈"，不是"上下文够长"。

**先把机制说准【代码可证】**：
- 一个 Member 在一道题上有一个 `competition_sessions` 会话；park 之后重新派给同一个 Member，会**复用同一个 session_id** 并记 `session.resumed`（`backend/competition/repositories/assignments.py:50-62`、`:91-99`）。所以"长会话"是 park→resume 反复发生的自然结果。
- 会话**不跨题**：session 的键是 (run, challenge, member)。跨题共享的只有方法记忆，而且记忆里过滤掉路径、payload、身份（`backend/memory/recall.py:28`、`:43` `safe_method`），同项目自产记忆不回灌（`docs/pentest.md:92-96`）。

**一个会话里当然有干扰**，而且有三类：
1. 工具噪声：扫描、爆破、fuzzing 的输出。治理是截断（`tool_output_bytes` 默认 16KB，`backend/core/config.py:101`）+ 长命令转后台作业 + `job_digest` 只回摘要（`backend/agent/job_digest.py`）。
2. 错误假设的固化：同一个错误方向被反复试。治理是压缩时把 `failed_paths` 标 `do_not_retry`（`backend/agent/compaction.py:9-16`），以及"记进度"机制——只有产生新事实/flag/证据才算 progress（`backend/agent/runtime.py:477-521`）。
3. 席位之间的二手信息：helper 拿的是召回方法库或固定 cross-check 契约，不是 primary 的实时状态（见 Q14）。

**"在一个会话"是不是打 CTF 的核心？**
不是。核心是**单题隔离 + 共享事实 + 平台判题**三件事。会话只是执行载体：
- 隔离保证一道题的脏状态不污染另一道题（每题一容器）；
- 共享事实保证换人/换会话后还能接上（黑板 + park 交接，`backend/members/execution/context.py:410-418`）；
- 判题保证"以为打出来了"不算数。

**如果面试官坚持"长会话就是有用"**：承认局部有用——省掉重新侦察的重复劳动；但代价是上下文膨胀和错误路径固化，所以我们用"压缩到上限就换人"来对冲（`rotate_after_compactions_without_progress` 默认 2，`backend/core/config.py:95`）。

### Q6（12:15）困难题有题目编号，你是按编号分发的，还是 Agent 自动识别的？

**结论**：**题目级是编号派发，题内是 Agent 自主**。这两级要分开说，否则听起来像"Agent 自己挑题"。

- 题目级：调度器按 `external_id` 给题派人，题从平台同步下来就已经有 id、分类、分数、难度（`backend/competition/services/scheduling.py:323-557`）。人只确认 workflow，不点题。
- 题内：Diamond 拆 Intent、按图状态补后续 Intent；helper 的互补方向由召回方法库或固定契约给出（`backend/core/diamond.py`、`backend/competition/services/scheduling.py`）。
- "自动识别"只发生在**分类兜底**：没有 category 字段时，先看 `category_map` 覆盖，再看 `flag_count > 1` 判成 pentest，再看关键词，最后看有没有活的远程容器（有则 `web+pwn`，否则 `misc`）（`backend/platform/tsecbench/adapter.py:362-394`）。这是**题型分类**，不是"识别题号"。

**追问怎么接**："编号从哪来"——平台 OpenAPI 的 `unique_code`，不是我们编的；"分类从哪来"——优先平台字段，平台不给才用规则兜底。

### Q7（12:40）flag 数量不是从官网 API 拿的吗？那不算自动识别吧，还是人为派发？

**结论**：对，`flag_count` 是平台 API 给的，所以"按 flag 数分配"是**元数据驱动的确定性规则**，不是 Agent 识别，也不是人为挑题。这点我现场说得含糊，应该直接承认。

**依据【代码可证】**：
- `flag_count` / `correct_flag_count` / `total_score` / `difficulty` 全部来自 `_normalise()` 里的平台原始字段（`backend/platform/tsecbench/adapter.py:402-410`）。
- `flag_count > 1` → `category = "pentest"`（`backend/platform/tsecbench/adapter.py:366-367`；对应提交 `386482d feat: classify multi-flag TSecBench challenges as pentest`）。
- 多 flag 的完成判定：`correct_flag_count >= total_flag_count` 才算整题完成（`backend/platform/tsecbench/adapter.py:626-627`）。

**要补的一句**：这条规则是"调度策略"，不是"解题能力"。它能让多阶段题拿到部分进展，但它不产生任何漏洞知识——这也是后面"榜单成绩和真实环境有差距"的原因之一（见 Q29）。

### Q8（13:06 / 13:19）腾讯靶场不会判定成作弊吗？规则上允许这么做吗？比如把 B 系列长程任务交给渗透 Agent

**结论**：规则禁止的是**答案泄漏和访问评测平台**，不是"你用几个 Agent、用什么调度策略"。把多 flag 题路由到渗透模式不碰这两条红线，因为判题仍然在平台、提交仍然走 adapter。但边界要主动交代。

**依据【代码可证】**：
- `backend/platform/tsecbench/defaults.py:7-9` 明确写"No credentials, account ids, run ids or agent tags belong in this module: the platform forbids baking secrets into an image, and the tests enforce it."
- `never_block` 三条：不搜题解/writeup/flag 站、不访问或扫描评测平台、不猜平台 token（`docs/pentest.md:139-145`）。
- guard 扫描工具调用与观察文本，命中平台地址/token 猜测/答案站/破坏性命令 → `member_guard_blocked`，该 Member 立即终止，线索作废（`backend/pentest/guard.py`）。
- 提示是要花钱的：读 hint 会按比例扣该题分数，所以默认 `allow_hints=False`（`backend/platform/tsecbench/adapter.py:639-641`、`IPC_Tsec/AGENTS.md:264`）。

**边界（要主动说，别等对方问）**：
- 如果赛事规则写的是"单 Agent 单会话"，那多席位/多容器就是规则风险，不是技术问题。我们默认并发 3 是**平台的容器上限**，不是自己造配额（`defaults.py:33`、adapter 的 `DEFAULT_INSTANCE_LIMIT` 注释）。
- 分类 override（`category_map={"*": "pentest"}`）是给"平台不给分类"的兜底，属于配置项，会写进 workflow 快照；它不是隐藏行为，评审能看到。

**追问怎么接**："那你怎么证明没作弊"——所有提交落在 `competition_submissions` 台账，来源是平台 adapter；容器里没有答案文件；记忆里不含 flag/payload。

### Q9（13:41）就是说它不允许把题目答案内置到 Agent 里，对吧

**结论**：对，而且我们是按"连方法都要脱敏"的标准做的，比"不内置答案"更严。

**依据【代码可证】**：
- 镜像里不烘焙凭据（`defaults.py:7-9`），token 走 secret store，不写进运行快照（README:85）。
- 记忆只存"方法"，不存 flag：`recall.safe_method` 过滤路径、payload、curl/wget、IP:port、尖括号/花括号（`backend/memory/recall.py:28`），同项目自产记忆不回灌（`docs/pentest.md:96`）。
- 被平台拒过的 flag 会写进记忆，并且**明确告诉下一个席位"不要再提交这些串"**，要求重新推导完整 flag（`backend/members/execution/context.py:436-448`）。这条很能说明问题：我们记的是"哪些是错的"，不是"答案是什么"。
- 分类/难度只影响调度，不影响题面内容（题目描述原样进 `challenge_description`，`context.py:507-509`）。

---

## 二、TSecBench 测评与失败归因（14:01–23:25）

### Q10（14:01）TSecBench V1 是什么场景？97% 完成率、3 小时，用的什么模型？

**结论**：TSecBench V1 是腾讯的自主 Agent 评测平台：题目带容器（web/pwn 远程目标）、带 `difficulty` / `total_score` / `flag_count`，每题一个 5 小时题窗，平台限制 3 个活跃容器。97% 是我那一轮 run 的完成率，**3 小时是本地 run 窗口，不是平台指标**。

**依据【代码可证】**：
- 平台特性集中在 `backend/platform/tsecbench/defaults.py`：网关后缀、5 小时题窗、实例地址会被回收复用（"同一 IP:port 在一轮里服务过 11 道不同的题"）、多 flag 计数、hint 扣分。
- 并发：`remote_concurrency = 3`（`IPC_Tsec/AGENTS.md:262`），adapter 里 `DEFAULT_INSTANCE_LIMIT` 注释写明"published cap (three active containers per task)"。
- 本地窗口：`duration_minutes` 默认 0 = 关掉本地 guard，让平台题窗说了算（`defaults.py:30-32`）。
- 模型：Member / Diamond / Ops 三把 key，`model = "deepseek-v4.1-flash"`，`reasoning_effort = "max"`（`IPC_Tsec/AGENTS.md:193-198`）。

### Q11（14:23）DeepSeek Flash 是 V4.1 还是？

**结论**：我们配的是 `deepseek-v4.1-flash`。代码里 `DEFAULT_MODEL = "deepseek-flash"` 只是平台网关的别名兜底，不是版本号。

**依据【代码可证】**：`backend/platform/tsecbench/defaults.py:26`；`IPC_Tsec/AGENTS.md:196,216,220,233`。

**追问怎么接**：不要把它说成"V4"，就说完整模型名；如果问"是不是官方限定的模型"，答：平台通过网关转发，我们只在配置里指定名字，实际服务版本由网关决定。这句能挡住"你怎么证明是 V4.1"。

### Q12（14:39 / 15:05 / 15:16）过程中最难的题是什么？难在哪？是 Web 第 18 题吗？分析过为什么没解开吗？

**结论**：Web 18。难在它是**单 flag 的深链**：前面任何一步断掉，整题 0 分，没有部分分。我们失败的不是"没思路"，是"链路太长 + 单题时间片太短 + 上下文丢失"三件事叠加。

**结构性原因（按可验证性排序）**：
1. **计分结构**：单 flag 题必须整链贯通；多 flag 题每个 flag 独立记进度（`docs/pentest.md:193`、`adapter.py:626-627`）。所以同样"打到一半"，多 flag 题有分，Web 18 没分。
2. **单题时间片**：当时 CTF 路径有 45 分钟 soft deadline（`per_challenge_minutes`），到点 park，退避 5/10/20/40 分钟。深链题被打断后，下一个席位要重新建立上下文。**该规则已在后续版本整条删除**（`backend/competition/policy.py` 不再有 `park_candidates` / `park_backoff_minutes`），现在只保留"连续空计划"判据（`graph_idle`）。
3. **上下文丢失**：压缩只保留 6 类结构化信息，链路上的中间产物（某个 token、某个偏移、某个上传路径）如果没进 `verified_facts` / `key_offsets`，压缩后就没了（`backend/agent/compaction.py:9-16`）。
4. **协作滞后**：helper 的方向来自召回方法库或固定契约，不是 primary 的实时状态（见 Q14）。

**要给的实验（比解释更有说服力）**：同一题固定模型，跑三组——单席不 park / 双席 / 单席但每 20 分钟强制 park。看 `challenge.park`、`assignment.helper_intent`、`context_compacted` 三类 run event 的时序。如果"不 park"那组能过，问题在时间片；如果"双席"更差，问题在协作；如果都过不了，问题在模型/工具。

### Q13（16:24 / 16:51 / 17:08 / 17:12 / 17:35）题目没答完，这三小时怎么计分？不应该六小时打满才开始？这三小时是平台给的还是你统计的？平台还会给这个时间吗？给"有效做题时间"？它怎么区分有效做题时间？

**结论（这里必须改口）**：
- 平台**不给**"有效做题时间"，只给每题 5 小时 deadline 和判题结果。
- 3 小时是**我本地 run 的窗口**，不是平台的计分口径。
- 我们内部能算的"占用时间"是 `attempt_started_at` → 释放的时间，park 期间不计；那是**调度用的**，不是评分用的。

**依据【代码可证】**：
- `defaults.py:71-74`："five hour deadline anchored at the first assignment; parking closes the box."
- `defaults.py:85-87`："The task window belongs to the platform, not to a local constant: the run must follow the declared end and drain there, not stop early."
- `policy.py` 原 `park_candidates`：soft deadline 是"一个慢题把槽位还回队列"的机制，不是评分。**该机制现已删除**，当前只有 `graph_idle`（连续空计划）会停题。

**对评论"待着解不开也该计时"的回应**（这句其实对你有利，要接住）：
> 同意，所以当时的 park 不是"不计时"，是"把槽位抢回来给别的题"，退避结束会再派。**这条时间片规则后来被删掉了**：现在不再按时间重排，只有连续 6 个空计划（图无新事实）才会把这道题判死（`graph_idle`）。真正被放弃的是"这一轮不再给它连续时间"，不是"这道题不算"。

### Q14（18:14 / 18:31 / 18:55 / 19:39 / 19:48）你说的两个 Agent 各干各的、没共享，这两个是什么？CTF 模式下是哪两个 Agent？有区别吗？干同样的活吗？只是并发？

**结论**：是我现场表述不清。**不是 CTF Agent 和渗透 Agent 两个进程**，是同一道题里的 **primary + helper 两个 Member 席位**（一题最多 2 个 solver，硬约束在 `policy.py:222-225`）。它们：
- **有区别**：primary 拿主攻 intent，helper 拿互补 intent（验证某个性质、试一条 fallback），不是同活并发。
- **共享**：黑板事实 + `competition_messages` 持久收件箱（sequence + 游标 ack）。
- **不共享**：各自的聊天历史，各自独立 `AgentSession`。

**依据【代码可证】**：
- helper 的 intent 由 `_ensure_helper_intent` 生成，方向优先取召回的方法库，取不到才用固定的 cross-check 契约（`backend/competition/services/scheduling.py`）。契约原文要求 helper"不要独立重做 primary 的完整分析，只own一个互补子任务，产出可运行的 artifact + SHA-256 + 运行命令"。
- 席位占用：primary / helper 位置 1、2，`assignments.py:39-49`。
- 消息：先落库 `competition_messages`，再 ZeroMQ over UDS 通知；sequence 与游标 ack 支持断点重放（README:83）。

### Q15（20:03）两个并发通过什么方式并发？不同任务吗？

**结论**：两个独立会话 + 两个独立 intent + 同一个容器/共享 workspace。并发是"任务级并发"，不是"同一个上下文两个线程"。

**依据【代码可证】**：`assignments.py:50-62`（每席位一个 session）；`scheduling.py:558-672`（每席位一个 intent）；helper 契约要求产物落在 `/workspace/shared/<member>/<task>/`（`scheduling.py:611-619`）。

### Q16（20:25 / 21:16）各干各的没问题，因为是两个任务，为什么会有协作问题？这个不应该是规划做的事吗？你要统一协调好

**结论**：协作问题不在"没共享"，在**共享的是二手快照，且没有实时仲裁**。规划确实应该统一协调，但当前 CTF 路径把协调拆成了两个时间尺度，中间有缝。

**具体缝在哪**：
1. helper 的方向来自**召回方法库或固定契约**，不是当前黑板状态；primary 转向了，helper 还在旧方向上（`scheduling.py`）。
2. Diamond 在 CTF 里是**图状态驱动**的：没有新事实/新 Intent 就不介入（README:138 "Diamond 在 CTF 里退到题内"）。它不做秒级仲裁。
3. 席位调度在 `CompetitionService`（按价值密度），意图调度在 Diamond（按图状态），两者不共享一个"当前该干什么"的全局视图。

**改进方向（说得出就能加分）**：把渗透路径的 Diamond LLM 规划轮（`backend/core/diamond_planner.py`，board 边沿触发 + 去抖 + 心跳）也接到 CTF 黑板上，用一份 read-only 的 STATE 做仲裁；STATE 不写回调度，数据库仍是唯一真源（`backend/pentest/state_doc.py:1-16`）。

### Q17（21:43）二进制我们也试过，纯 Claude Code 什么都不做也能打通，二进制我觉得比较简单，需要分析一下为什么二进制没打出来

**结论**：不辩解，给可检验的假设 + 实验设计。我现在能给的四个假设：

1. **交互式调试被超时切断**：前台 bash 60 秒超时（`docs/ctf-mode.md:122`），gdb/pwntools 交互必须转 `job_start`；如果模型没转，exploit 会在关键一步断掉。
2. **偏移/地址在压缩中丢失**：pwn 依赖精确的 `key_offsets`；如果压缩时这些没进 `key_offsets`，下一轮等于重来（`compaction.py:9-16`）。
3. **模型在精确 API 上易错**：pwntools 的 `remote/recvuntil/sendline` 参数错一个就静默失败；flash 模型在长 API 序列上比在自然语言推理上更容易犯这类错。
4. **中断成本**：binary 调试是"连续状态"任务，任何中断（换席、压缩丢偏移、容器重建）代价都高。（注：旧版 45 分钟 soft deadline 已整条删除，现在靠 `graph_idle` 判死与 `reaped-idle`。）

**实验**：同一道 pwn，跑 (a) 强制 `job_start`（不阻塞前台）；(b) 关闭压缩；(c) 现状。三者对比就能定位是"超时"、"压缩"还是"模型"。

**不要说的话**："二进制比较简单所以没打出来不合理"——这句会被反问"那你是说你的 Agent 不行？"。改成"二进制对**连续状态**的要求最高，而我们的调度是时间片制，这是结构性不匹配"。

### Q18（22:23 / 23:20）最难的应该是 B-2，多阶段的，排行榜前几名没打完的基本都是 B-2。为什么 Web 18 没打，B-2 却打出来了？有分析吗？就还是两个没协作？

**结论**：不是协作问题，是**计分结构 + 路由**共同决定的，而且这个解释是可以被数据验证的。

1. **路由**：B-2 多 flag → `flag_count > 1` → 走渗透模式（`adapter.py:366-367`）。渗透模式的完成语义是"每个 flag 独立记进度"，打通前几阶段就有分（`docs/pentest.md:193`）。
2. **计分**：Web 18 单 flag，必须整链贯通才有分；B-2 分段得分。
3. **调度**：渗透是 10/25/40 分钟阶梯 + Board 驱动 + `plan_next`；CTF 当时是 45 分钟 soft deadline + 价值密度（该时间片现已删除，改为 `graph_idle` 判死）。多阶段题在 Board 模式下有"阶段"这个概念，在 CTF 模式下没有。

**所以正确的说法是**："B-2 打出来"不等于"B-2 比 Web 18 简单"，而是"B-2 的部分进展能被计分，Web 18 不能"。这也是榜单的一个偏差：**分段计分的题天然比单链题更容易出成绩**。

**如果对方追问"那你怎么证明"**：看 `competition_submissions` 里 B-2 的提交序列——如果是 3 次提交、前两次 wrong/partial、第三次 correct，就证明是分段推进；Web 18 如果只有 0-1 次提交，说明连提交点都没到。

---

## 三、泛化性与真实环境（23:56–29:04）

### Q19（23:56 / 24:02）你觉得这个框架的泛化性怎么样？本来只打 CTF，用到实际环境效果会怎么样？如果不好，要改造什么？

**结论**：**平台适配层泛化好，环境泛化差**。换比赛平台是一天的事（adapter + workflow preset），换到真实企业环境是另一套东西。

**泛化好的部分【代码可证】**：
- 平台适配：GZCTF / TSecBench / ret2shell / ichunqiu 四个 adapter，加新平台只写 adapter（`backend/platform/AGENTS.md:3` 明确"本目录是唯一允许写入平台个性化逻辑的地方"）。
- 题型适配：分类决定工具集（web/pwn/reverse/crypto/misc/ai/osint），缺工具可自装（README:47-71）。
- 运行环境：Docker / local 两种 sandbox backend（`config.py:83`）。

**泛化差的部分**：
1. **没有资产模型**：CTF 是"一道题一个目标"，真实环境是"一堆资产 + 归属 + 授权范围"。渗透模式补了资产/覆盖/证据（`docs/pentest.md:17-22`），但没有 AD、内网横向、凭据复用这些真实域。
2. **完成判定依赖平台**：真实环境没有 judge，只能靠"证据链 + 人工复核"，这会拖慢闭环。
3. **没有对抗**：真实环境有 WAF、EDR、蜜罐、流量审计；我们现在只有 `never_block` 和命令 guard，没有对抗鲁棒性。
4. **调度假设有分数**：真实环境没有 score/difficulty，价值密度算不出来。

**要改造的四件事**：资产与授权模型 → 证据与复核闭环 → 对抗鲁棒性（噪声/诱饵/封禁）→ 价值估计（没有分数时怎么排优先级）。

### Q20（24:34）更倾向于渗透模式，对吧？

**结论**：是。因为它的完成语义（目标 + 证据）更接近真实交付，而且它允许"部分完成"——真实项目本来就是分批交付的。

**补一句**：但渗透模式现在也只在"单题多端口"这个粒度上验证过，不等于企业内网。

### Q21（24:51 / 25:12）你打过除了 CTF 靶场之外，一些开源的、模拟真实环境的长程任务吗？我觉得还是有点简单，有点像单点

**结论**：打过，但同意"偏单点"。我打的靶场是"一道题开多台靶机/多端口/组件链"，本质还是**单目标**，不是企业内网。

**要主动承认的**：这类靶场的"长程"是**步骤多**，不是**状态空间大**。真实内网的长程是"前一步拿到的凭据决定后一步能去哪"，有分支、有回退、有权限边界；我们的靶场更多是线性链。

### Q22（25:50 / 26:04 / 26:41 / 26:51）什么意思？这种泛化的 Agent 去打 CTF 效果就不好了？就你那个渗透 Agent。是什么靶场？这个靶场有什么特色？多步骤的吗？

**结论**：不是"泛化 Agent 打 CTF 不好"，是"用真实环境的假设去打 CTF 会亏"——CTF 的题面是**被设计过的**，有明确入口和唯一解；真实环境没有入口提示，要先做资产发现。反过来，CTF 训练的"快速试错"在真实环境会被 WAF/封禁惩罚。

**靶场特色**：一道题多台靶机、多个端口、组件组合（CMS + 中间件 + 数据库），要走"侦察 → 指纹 → 漏洞验证 → 利用 → 提权/横向 → 取证"。

### Q23（27:33 / 27:46 / 27:58 / 28:34 / 28:43 / 29:04）最后也是拿 flag 吗？举办比赛怎么还不给完整附件？这个多步骤的能总结一下吗？跟 CTF 有什么区别？有哪些步骤？是很多组件、还是漏洞 CMS 组合的链路任务？它是一道题？一道题开很多靶机，那不就是开很多端口，那不就是长程任务？就一个靶场，只是开了很多端口，是吧？

**结论**：是拿 flag，但 flag 只是"证明"，不是"交付"。多步骤的总结：

| 阶段 | 输入 | 产出 |
| --- | --- | --- |
| 范围确认 | 题目给的网段/域名 | 授权边界、禁止项 |
| 资产发现 | 网段/域名 | 主机、端口、服务 |
| 指纹 | 服务 banner / 页面 | 组件与版本 |
| 漏洞验证 | 版本 + 已知 CVE | 可复现的验证请求 |
| 利用 | 验证过的入口 | shell / 凭据 / 数据 |
| 提权 / 横向 | 当前权限 | 更高权限 / 新资产 |
| 取证 | 目标文件 | flag + 证据 |

**关键要接住的一句**："一道题开很多靶机 ≠ 长程"。端口多是**搜索空间大**；长程是**依赖链**——前一步的产出是后一步的输入。很多靶场是"多端口但彼此独立"，那还是并行的单点，不是长程。这句话能直接回应"有点像单点"的质疑：**你说得对，端口多不等于长程，我们现在的靶场大部分是并行单点**。

**关于"不给完整附件"**：比赛常见做法是只给入口（域名/IP），附件是线索不是答案；这也逼着 Agent 做资产发现，反而是更接近真实的设定。

---

## 四、实习经历与竞品分析（29:32–38:17）

### Q24（29:32 / 29:54）你实习时没在真实环境里打过吗？那你为什么不用你那个渗透 Agent？

**结论**：没有在客户真实环境打过；不用自己的 Agent 是**合规和审计**问题，不是能力问题。

三个理由：
1. 客户环境不允许把自建 Agent 接进去，数据出域、凭据托管、操作审计都过不了。
2. 公司有自己的 Attack Agent，走的是公司统一的资产、审批、留痕链路。
3. 时间：适配客户环境（网络、代理、凭据）比自己打一遍还慢。

### Q25（30:07 / 30:43 / 30:46）你觉得这个 Attack Agent 效果怎么样？它是怎么探测资产的？你有分析过吗？

**结论**：【观察】中等偏上，强在"有资产台账、有审批、有留痕"，弱在"探索性"——它更像"按清单执行"而不是"自己找路"。

资产探测我看到的是：被动/主动结合——域名与证书、端口与服务指纹、爬虫与目录探测；权威性来自公司的资产库，不是它自己扫出来的。**我没有读过它的实现**，这条只能说到"观察"级别，不能装成分析过。

### Q26（31:38 / 31:50 / 32:21 / 33:48）它这个"纠正"，有没有可能把正确的纠成错误的？那这种情况效果不就变差了？那这不还是把错误信息给规划了，规划不还是会规划错？但纠错肯定会干扰，否则没意义，你要么给 worker 要么给规划，对吧

**结论**：会，而且这是纠错机制的固有风险。所以设计上要守三条：

1. **纠错不能改写事实，只能新增"待验证假设"或"负面事实"。** 事实只能由可验证的工具结果写入黑板（我们的 `publish_fact` 就是这么约束的）。
2. **纠错的来源必须是可验证的**（工具输出、判题结果、二次探测），不能是另一个模型的自省——模型自省纠错的假阳性最高。
3. **决定"给 worker 还是给 planner"要按错误类型分**：
   - 工具层错误（参数、路径、权限）→ 给 worker，重试即可；
   - 观察冲突（端口/版本不一致）→ 给 worker 做二次验证；
   - 计划偏离（方向连续失败）→ 给 planner，换方向；
   - 事实级冲突（两个证据矛盾）→ 不进任何一层，进"待复核"。

**回答"纠错肯定有干扰"**：对，没有干扰的纠错等于没纠错；关键是**干扰的边界**——只干扰"下一步做什么"，不干扰"已经证了什么"。

### Q27（33:57 / 34:22 / 34:32 / 34:49）纠错质量取决于纠错逻辑，所以这个纠错逻辑是什么？有分析吗？那你的 Agent 有这个逻辑吗？有纠错功能？你觉得有必要要这个纠错？那怎么可以？

**结论**：我没有一个通用的"观察纠错器"，但有四个局部的纠错机制，而且我认为**通用纠错器不该是优先级最高的事**——先把"事实可验证"做好，纠错是副产品。

我们已有的四个（【代码可证】）：
1. **平台判题即纠错**：提交被判 wrong 会写 `rejected-flag` 记忆，同时把判错结果落进 `flag_submissions` 台账；下一个席位会拿到"已验证/被拒"计数和拉黑清单（"这些串不要再提交，重新推导完整 flag"），错旗≥2 且无正确旗时直接判定"已拿到凭据"的声明不成立，重复提交同一个被拒值会在入队闸门被拒绝（`backend/core/flag_stats.py`、`context.py:436-450`）。
2. **无效动作打断**：模型给空参数/非法工具名，运行时按契约打断（`docs/ctf-mode.md:119`）。
3. **park 交接**：park 时生成 digest，记录"确认了什么、排除了什么、下一步命令"，接手者不重复（`backend/competition/services/artifacts.py:298-330`；`context.py:410-418` 的【park 交接】）。
4. **换人**：连续压缩无进展就 rotate（`runtime.py:686-711`、`config.py:95`）。
5. **guard**：命中禁令直接终止该 Member，线索作废（`docs/pentest.md:145`）。

**必要性**：有必要，但**不是"纠正观察"，是"防止错误扩散"**。真实环境里最贵的错误不是"这条命令错了"，是"错误的结论被写进事实，后面所有规划都建在它上面"。

### Q28（35:54 / 36:47）我听下来你这个渗透 Agent 跟那个 text 比较像，你们两个架构上有什么不同？分析过吗？只是叫法不一样？

**结论**：我没读过对方的实现，只能按**可观察行为**比，不能装成架构对比。能说的三点不同：

1. **判定源不同**：我们的"事实"必须由工具结果写黑板，完成必须由平台判题或证据证明；如果对方是"规划器判断完成"，那它的闭环更短但更容易自欺。
2. **席位模型不同**：我们是"一题两席 + 独立会话 + 共享黑板"，不是"一个主 Agent 调一堆工具"；协作产物要落库（sequence + 游标）。
3. **约束模型不同**：我们把 `never_block` + `denylist` 做成派发时注入的硬约束，命中即终止；如果对方是"提示词里劝告"，那不是同一层的东西。

**如果被追问"是不是只是叫法不一样"**：承认可能——没有代码就没有发言权；我能证明的只有"我们这边这些约束是代码强制的，不是 prompt 劝告"。

### Q29（37:20 / 38:17）这个榜跟实际环境差距还是有的，题目都编好、分类都分好，就算不把攻击路径编进去，写一些针对性 SQL 再调度，也能打出比较好的成绩，你有没有这种感觉？题目按类别调度起来，可能也能打比较好的成绩吧

**结论**：有，而且这是我们这套东西最大的"成绩含金量"问题，我同意这个判断。

**为什么**：分类和分数本身就是强先验——知道这是 web、这是 24 分、这是 medium，调度器就能做出接近最优的取舍；模型只需要在"这一类"里试，不需要先判断"这是什么"。真实环境没有这些先验。

**但要补一句公平的**：分类不注入攻击路径，也不降低单题的难度；它降低的是**选择题的难度**（先打哪个、打多久）。所以"调度能拿分"是真的，"调度能替代解题"是假的。

---

## 五、设计缺点与上下文治理（39:37–45:32）

### Q30（39:37 / 40:09 / 40:23）你这个渗透 Agent 的设计思路是什么？你觉得这个设计上还有什么缺点？如果让你后续再做，还有什么提升空间？

**设计思路一句话**：**用"证据"代替"分数"作为完成信号，用"Board"代替"对话历史"作为协调媒介，用"阶梯"代替"价值密度"作为调度依据。**

**缺点（挑最硬的四条说）**：
1. **规划与调度分离**：规划在 Diamond（图状态/tick 驱动），派席在 CompetitionService（价值密度），两者没有共享的全局视图；CTF 路径尤其明显（Q16）。
2. **协作靠召回快照**：helper 的方向来自方法库召回或固定契约，滞后且可能过期（`scheduling.py`）。
3. **摘要无预算**：压缩摘要的 6 个 list 没有条数/字节上限，反复压缩会越滚越大（Q34）。
4. **完成强依赖平台**：离开 judge，完成判定要退化成人工复核，闭环变慢。
5. **没有对抗鲁棒性**：WAF/EDR/蜜罐/封禁都不在模型里。

**提升空间（按 ROI 排）**：全局 STATE 仲裁 → 摘要预算与去重 → 事实图谱的检索式上下文（而不是摘要式）→ 对抗与噪声。

### Q31（41:45 / 42:03 / 42:19）总结啥呢？对后续有什么帮助？总结之后呢？要给规划 Agent 吗？那你现在规划 Agent 不是这么设计的吗？你不需要把前面的东西拿一起来规划吗？

**结论**：总结的产物是 **park digest + STATE**，两者都进"结构化状态"，不是进对话。Diamond 规划时读的是**投影**（board / project_detail），不是全文。

- **park digest**：park 时写"确认了什么、排除了什么、下一步命令"，下次派席注入【park 交接】（`context.py:410-418`）。
- **STATE**：T2 在 0.85 × context 或 board 指纹变化时写 `state-NNNNNN.md`，T3 在新席位首段注入；最多 150 行，固定键序 `CAPS / SCORE / ALLOC / PARKED / QUEUE / INTEL / NEXT`，不含 flag/token（`backend/pentest/state_doc.py:1-16`，`docs/pentest.md:127-135`）。
- **Diamond 怎么"拿前面的东西"**：它读 board 快照和 `project_detail`（事实、intent），不是把历史对话拼进去。这就是"拿一起来规划"的方式——**通过结构化状态，而不是通过更长的上下文**。

### Q32（43:15 / 44:30 / 44:39 / 45:21 / 45:25）长程任务或多步靶场或真实环境，context 持续增长超过模型输入上限怎么办？有什么好设计？现在考虑过吗？没考虑打算怎么设计？上下文压缩会不会丢重要信息？压缩逻辑是什么？你是全文事实提取吗？那这个还是会越来越大呀

**现在的机制（【代码可证】）**：
1. **触发**：token 估算超过 `context_token_limit × 0.75` 就压缩（`config.py:88-89`，`context.py:145-156`）；模型未知时退回字节上限（默认 1MB，`config.py:102`）。token 估算用 CJK/ASCII 分档 + provider 实际用量校准（0.5–2.0，权重 0.3，`context.py:12-17,133-142`）。
2. **保留**：head（任务）+ 最近 8 条（`keep_recent_messages`），并且裁剪时避开"孤立的 tool result"——不然 provider 会直接拒（`compaction.py:166-203`）。
3. **摘要**：不是全文提取，是**schema 约束的语义摘要**，6 个键：`verified_facts` / `failed_paths` / `open_questions` / `artifacts` / `key_offsets` / `next_hypotheses`（`compaction.py:9-16`）。要求：事实必须带 evidence，失败路径标 `do_not_retry`，偏移要精确，不许编造，不许放凭据。
4. **降级**：语义压缩失败或返回空 → 退回确定性摘要（保留开头 + 尾部长尾 + 已调用工具名），**不抛异常**（`compaction.py:206-238`、`:58-121`）。理由写在注释里："losing summary quality costs context, while raising would cost the whole task."
5. **上限**：单轮最多压 3 次，超过就只保留投影、停止追加，防止重建循环无限增长（`runtime.py:598-611`）。
6. **换人**：连续 2 次压缩没有新进展就 rotate（`runtime.py:686-711`）。
7. **真源不在上下文里**：原始事件在 `agent_events`，压缩只改"后续模型看到的投影"，不抹原始事件（README:81）。这条最重要——**压缩是可逆的，前提是事件还在**。

**会丢信息吗？会。** 丢的是"没进 6 个键的中间产物"：某个临时 token、某次失败的完整 stderr、某条没写进 fact 的观察。缓解手段是"要求证据化"——事实必须带 evidence 才能进摘要，反过来说，没带证据的东西本来也不该被信任。

**"全文事实提取吗？"** 不是，是**选择性抽取**。全文提取会把噪声也留下来，而且成本随长度线性涨；选择性抽取的风险是漏，所以我们用"失败路径 + 关键偏移"这两个键来兜底最贵的漏项。

**"那这个还是会越来越大呀"——对，这是当前实现的真实缺陷**：
- `verified_facts` 等 list 没有条数上限；
- 每次压缩会把上一次次摘要并入（`deterministic_summary` 里 `summary[key].extend(...)`，`compaction.py:104-120`），旧的条目会重复累积。

**应该怎么改（这就是"提升空间"）**：
1. **条目去重 + 合并**：按 evidence 归一化（文件+偏移、命令+输出 hash），同一事实只留一条。
2. **预算**：每个键给条数/字节上限，超了按"最近使用 + 是否被后续引用"淘汰。
3. **引用化**：摘要里只留事实 ID 和一句 claim，全文回黑板/artifact 取——摘要变成索引，不是副本。
4. **分层**：会话投影（可压）→ 黑板事实（结构化、可检索）→ 事件日志（不可变）。上下文只装"当前决策需要的切片"，用检索补齐，而不是"把历史压小"。
5. **子代理隔离**：长链路拆成子任务，各自短上下文，只回摘要和 artifact——这是比压缩更彻底的解法。

---

## 六、追加轮：框架原理与 Artex 对比（对应追加第 4–9 问）

> 这轮对方手里有 Artex 的源码，问的是"你怎么搭的、为什么这么搭"。纪律不变：结论先行，再指代码。Artex 侧的证据在本机 `C:\Users\Pure Stream\Desktop\Empty\ARTEX`，行号按当前 HEAD。

### Q33（追加第 4 问）Artex 是怎么组织一次针对某个网站的渗透的？它的自动化是怎么做的？

**结论**：它把一次渗透做成"Postgres 里两张图 + 一个事件循环"。planner 是唯一的 intent 生产者，worker 从**前沿队列**里领一个 intent 去跑真实工具，把观察写回图；图一变就唤醒 planner，直到 `prove_goal` 关闭目标。**自动化不在"模型自己规划"，而在"程序驱动 + 图约束"。**

**链路（【代码可证】Artex）**：

| 步 | 发生什么 | 位置（ARTEX/） |
| --- | --- | --- |
| 1 | 建任务：同一事务建 `explorations` 与 `kind=fact/state=origin` 的根节点 | `server/manager.go:1045`、`db/tasks.go:186-218` |
| 2 | 目标分解：goals 角色写 `set_goals/set_constraints/add_task_scope`（MaxTurns 8） | `server/goals.go:28-65`、`agent/goals.go:99-164` |
| 3 | 起循环：1 个 planner + N 个 worker goroutine（默认 3） | `server/engine.go:835-859`、`server/manager.go:367-379` |
| 4 | planner 轮：debounce 合并突发 → 读 situation（图概览预取 + 刚结束的 intent + 覆盖台账）→ 发 0..N 个 intent | `server/engine.go:930-1000`、`agent/planner.go:469-520` |
| 5 | 只有 `addOneIntent` 能发 intent；parent 必须是 fact/finding，资产不在范围则拒发 | `agent/tools.go:1187-1242` |
| 6 | worker 领活：`Frontier(20)` 里挑一个，CAS 把 `open→running` 并写 `unclaim_token` + `last_heartbeat_at` | `server/engine.go:1499-1506`、`db/exploration.go:1240-1324` |
| 7 | 执行：心跳（15s 续、90s TTL）、guard、预算；Bash 子进程强制走录制代理并信任其 CA | `agent/worker.go:228-251` |
| 8 | 回写：`record_fact`（yields 边）、`report_finding`、`insert_assets`；intent 结束 `NotifyDone` → 唤醒 planner | `agent/tools.go:1580-1586`、`server/engine.go:1417` |
| 9 | 收尾：`prove_goal` 要求证据 `confidence=observed` 且 `source≠target_response`，全部 met → done | `agent/tools.go:1342-1377`、`server/engine.go:1023-1032` |

**"自动化"具体自动在哪（这才是重点）**：
1. **事件驱动 + 防抖**：不是固定轮询；连续 notify 被合并成一拍。多数唤醒 `dispatch 0` 是设计而非故障（README:190）。
2. **失败能回收**：心跳被拒 → `AbortWorkClaimLost` 丢弃该 worker 的结果；`claimSweepLoop` 每 15s 把过期认领放回 open（`server/engine.go:1067-1086,1095-1119,1337-1340`）。
3. **两级预算**：task / intent，接近上限强制 wrap-up；剩余预算不够跑一个 worker 就不起（`agent/budget.go:15-77`、`server/engine_budget.go:56-90`）。
4. **人在环是代码强制**：`ask` 规则挂起等人工；argv 前缀精确匹配；target gate 在 **dial 时**用新鲜 DNS 再判一次；噪声治理分档限速；工具输出用 nonce 框成数据（`guard/guard.go:183-224`、`intercept/target_dial.go:38`、`egress/egress.go:53-57`、`agent/untrusted_boundary.go:18-24`）。
5. **证据**：内嵌 MITM 代理逐条落 exchange，finding 的 `traffic_refs` 与快照同事务绑定（`evidence/store.go:202-215`、`db/schema.sql:1265-1291`）。

**一句话**：Artex 的自动化 = 程序编排 + 图约束 + 模型只做两个判断（开方向、判目标）。

**追问怎么接**：
- "它靠什么不跑偏"：scope 表 + target gate + argv 规则 + 预算，四道都在代码里，不在 prompt 里。
- "模型判完成会不会自欺"：会，所以它拒收 `target_response` 来源的证据（`agent/tools.go:1355-1360`）；但"目标是否被证明"仍是 planner 的判断，没有外部判题。

### Q34（追加第 5 问）你自己的框架和 Artex 比，哪些更好？解决了它什么问题？

**结论**：不是"谁更强"，是两套**完成语义**和**隔离边界**。Artex 面向企业资产 + HTTP 证据；IPC 面向比赛 + 判题。各自有对方没做的东西，答的时候两边都要给。

**我这边更实的六点**：

| 维度 | IPC_CTFAgent | Artex | 差别在哪 |
| --- | --- | --- | --- |
| 完成判定 | 平台判题（`correct` + 全 flag）是外部真值；渗透用证据链 + 独立复核 Intent | `prove_goal` 由 planner 判断 + 证据门控 | 我们有外部真值；它的门控很严，但仍是自证 |
| 隔离 | 每题一个 Docker 容器，工具可装且不落宿主 | 同进程 goroutine，只有每 intent 的工作目录 | 我们有进程/文件系统边界，它靠 scope + 审批 |
| 席位协作 | 持久消息 + 游标 ack + 黑板增量推送 + 互补契约 | worker 间无直接消息，只能搜别人 trace | 我们能"对话"，它只能"看日志" |
| 恢复 | 事件流可重放、session 复用、writer epoch fencing | 每 intent 一段会话，取消即丢，靠图重建 | 我们换人可续，它换人重来 |
| 上下文 | 六键 schema 压缩 + 降级 + 三档 STATE + rotate | SDK 压缩 + 冷节点 digest + 实验 noa | 都有，我们"调度化"，它"图化" |
| 比赛闭环 | 四个平台 adapter + 判题 + WP | 无 CTF 判题（Go 侧未找到） | 这块它没有 |

**Artex 比我做得好的（要主动说，否则显得没读代码）**：
1. **资产模型**：公司级共享资产图 + 覆盖台账，跨任务复用；我们的资产/覆盖只在项目内。
2. **流量证据**：录制代理 + 浏览器扩展 + 回放 + retester；我们的证据是文件 SHA-256，没有请求/响应级录制。
3. **安全边界**：argv 前缀、dial 时判定、噪声治理、untrusted 边界、密钥按列 AAD 加密；我们只有 `never_block` + `denylist` + 命令 guard。
4. **预算**：token/turn 两级 + wrap-up reserve；我们只有 turn 上限 + 时间片 + attempt quota。
5. **部署**：单二进制 + 内嵌 UI，Postgres 唯一依赖；我们 FastAPI + Docker + 前端。
6. **自我改进**：RSI 三层循环 + 证据门控（虽然是 shadow）；我们只有方法记忆。

**"解决了它什么问题"——挑三条站得住的**：
1. **判题闭环**：它的"完成"最终是 planner 说 `prove_goal`；比赛里这会自欺。我们把完成外置给平台，模型只负责"下一步"。
2. **多题并行污染**：它所有 task 共享一个工具环境和一个 workDir，装个工具/改个文件会影响别的 task；我们每题容器。
3. **worker 协作**：它的 worker 只能领一个 intent、靠搜 trace 间接复用；我们把消息做成持久收件箱，协作是一等公民。

**追问怎么接**：
- "那你们不如它？"：资产、流量证据、审批、预算是它的主场，我们没做，不装。
- "你说的隔离它没有？"：它有 scope/审批/代理，**安全边界比我们细**；没有的是容器边界。这两件事要分开说。

### Q35（追加第 6 问）子 agent 出错、或者死循环一直出不了结果，怎么处理？

**结论**：四层，按"谁先发现"排：会话内 → 席位级 → 调度级 → 系统级。每层都有阈值和退出条件，不靠"模型自己觉得卡住了"。

**1）会话内（runtime）**
- **重复批次**：同样的 tool_calls 连续出现 ≥ 8 次（下限 3）→ 写 `loop_detected` → 抛错终止该会话（`runtime.py:231,260,1294-1303`）。
- **动作指纹**：12 窗口内相似动作 ≥3 告警、≥5 中断（窗口 `deque(maxlen=12)`：`base_member.py:80`；判定 `graph_actions.py`；打断 `native.py:299-319`）。
- **超时/预算**：单轮 900s / 无进展 300s / 读 300s；`max_turns` 默认 0（不限）。触顶后进入 wrap-up：追加一条收尾指令、`member_settle_turns` 轮内只允许 conclude/intent/flag，然后记 `exhausted`（`agent/runtime.py`、`config.py`）。
- **截断续写**上限 3 次（`runtime.py:935-947`）。

**2）席位级（native / dispatch）**
- **无进展**：只有产生新事实/flag/证据才算 progress（`runtime.py:477-521`）；连续 2 次压缩无进展 → `rotate`，换人重放压缩后的投影（`config.py:95`、`runtime.py:699-758`）。
- **stall**：连续 3 次 → 该席位延后 180s（`orchestrator.py:48-50`、`dispatch.py:308-326`）。
- **guard 命中** → `stalled` 且 `retryable=False`，直接终止（`native.py:359-386`）。
- **provider 错误**按可重试分类，3 次退避（`adapters.py:149-152,862-989`）。

**3）调度级（scheduling）**
- **park**：原为 45 分钟软截止 → 释放席位 + 交接摘要 + 5/10/20/40 退避（**该时间片已删除**）；现在只剩 `graph_idle`（连续 6 个空计划）判死与 `reaped-idle`（15 分钟无席位）。
- **intent 租约 30s**，每 tick 回收过期；写者 epoch fencing 挡旧写（`config.py:80`、`orchestrator.py:173`、`edge_store.py:301-319`）。
- **成员失败退避** 10/30/90/300s（`orchestrator.py:46`、`dispatch.py:275-298`）。

**4）系统级（watchdog）**
- 300s 诊断 / 900s 取消 / 1800s 交接；有 running job 时不越过诊断（`watchdog.py:5-9,44-70`、`recovery.py:301-407`）。

**弱点也要说（不然一追问就露）**：
- 循环检测是**结构指纹**，heredoc 之类近似命令会漏（`graph_actions.py` 自己注明的）。
- 原生流式路径**没有 HTTP 级重试**，只有 `stream_options` 400 回退一次（`conversation.py:240-256`）。
- 30s 租约 vs 900s 单轮，靠逐轮 renew 撑；renew 慢就会被回收（`native.py:298`、`sessions.py:37-54`）。

**追问怎么接**："死了怎么发现"——四层任一层都写事件（`loop_detected`/`stall`/`park`/`rotation`），可查、可复盘。"能不能自愈"——能到"换人 / 重放"，不能到"自动改策略"。

### Q36（追加第 7 问）你这个 agent 是用什么框架写的？Claude Code 式运行时，还是 LangGraph 式自定义流程？

**结论**：**不是 LangGraph，也不是 Claude Code 派生**。是"自写 harness + 自写编排器"：形态上最接近 Claude Code（模型在运行时里选下一步），但**编排权在代码和 Postgres 手里**。

**"没用框架"要给出可核对的证据**：
- `pyproject.toml` 依赖只有 fastapi / uvicorn / pydantic / requests / psycopg / sqlalchemy / alembic / grpcio / pyzmq 这类基础设施（`pyproject.toml:10-25`）。
- `langgraph` / `langchain` / `crewai` / `autogen` / `llama_index` / `semantic_kernel` / `pydantic_ai` / `smolagents` 全 0 命中。
- `import openai` / `import anthropic` 也是 0；HTTP 自己拼：`/chat/completions`、`/responses`、`/v1/messages`（`members/adapters.py:1054-1090`），header + `stream=True` 自己写（`competition/conversation.py:210-240`）。
- 也不用 codex / claudecode / pi 当 worker（README:44 明说"从零设计了一套 Harness"）。

**两层控制平面（这是最值得讲的一句）**：
- **会话内**：AI 控制流——模型决定下一步调什么工具，运行时只负责"执行—记账—压缩"。
- **会话外**：程序控制流——谁上、何时换人、何时 park、何时算完成，全是代码 + SQL。

**对比 LangGraph**：图框架把状态放在图对象 / checkpoint 里，适合"流程确定、分支有限"；我们的流程是"模型自由发挥 + 程序兜底"，需要**可重放、可 fencing、可换人**，所以状态必须落在 Postgres 的事件流里。

**追问怎么接**：
- "那你们算什么架构"：event-sourced agent runtime + 外部调度器。
- "为什么不直接用 LangGraph"：三个硬需求它给不了——跨进程租约/fencing、会话重放、按席位换人。

### Q37（追加第 8 问）这个 flow 怎么设计？中间有 loop 怎么写？子线程调度怎么做？纯手撸调 HTTP？

**结论**：是纯手撸，但"手撸"的是**编排**，不是模型。真实形态的伪代码（省掉事件记账）：

```python
while not cancel:
    if budget_exhausted(turn): return "turn_budget"
    messages += before_turn()                 # 注入队友消息 / 黑板增量
    messages = compact(messages)              # 六键摘要 + 失败降级
    if rotation_requested: return "rotate"    # 连续压缩无进展 → 换人
    turn = adapter.turn(messages, stream)     # 一次 HTTP 流式调用
    messages += turn.messages
    if not turn.tools: return "idle"          # 没有工具调用 = 会话结束
    if same_batch(turn.tools, last) >= 8: raise LoopDetected
    for group in groups(turn.tools):          # 只读可并发，副作用串行
        for call in group:
            messages += record_tool_result(call, executor.execute(call))
        if terminal(group): break
```

对应实现：`runtime.py:1233-1315`（同步）、`1318-1414`（异步）；工具分组 `1039-1072`；执行与并发 `1459-1476`。

**子线程调度（三层，别混着说）**：
1. **调度器线程** `ipc-orchestrator`：daemon，`interval` 默认 2s，tick 里做租约心跳、资源对账、派席（`orchestrator.py:118-123,151-173`）。
2. **成员池**：`ThreadPoolExecutor(max(4, 10 × max_members_per_challenge))`，一个席位一个 future，内部跑 `run_async`；阻塞的 provider turn 用 `to_thread` 隔离，保住事件循环可取消（`orchestrator.py:62-70`、`native.py:468`、`runtime.py:1358-1361`）。
3. **竞赛协调器**：另一条线程 `ipc-competition`，1s tick，30s supervisor 复活；长命令走 `JobService → sandbox.exec_detached`，不阻塞会话（`competition/service.py:66-104,292-318`、`job_service.py:32-75`）。

**为什么不"一个 agent 一个线程池任务"就完事**：因为要能暂停、取消、换人、重放。线程只是执行载体，状态在 Postgres。

**追问怎么接**：
- "纯 API 调用会不会很脆弱"：会，所以重试/超时/降级都是自己写的；代价是没有框架现成的 checkpointing。
- "loop 会不会写死"：会，所以每次循环都有退出条件（预算/轮换/重复批次/无工具/取消），退出原因全部落事件。

### Q38（追加第 9 问）planner 规划完成后怎么分配给多个子 agent 协同？

**结论**：要分路径说。**CTF 路径里 Diamond 是规则协调器**——真正的规划分散在三个尺度：调度器决定"哪道题/哪个席位"，Diamond 决定"往哪个方向"，Member 决定"下一步做什么"；**渗透路径里 Diamond 已经是模型规划器 + 派发者**（把 ARTEX 的 planner 与 goals 两个角色合并进来，见 `backend/core/diamond_planner.py`）。下面以 CTF 竞题为例。

**具体链路（以一道 web 题为例）**：
1. **进池**：平台同步出 score/difficulty/category；调度器算价值密度 = 分数/预期分钟 × aging ÷ (1+attempts) 挑题（`policy.py:103-127`）。
2. **开 primary**：`plan_assignments` 给出 `role=primary` → `assign` + `assignment.started` 事件 → orchestrator 起会话；Diamond `bootstrap_ctf_intent` 建第一个 CTF intent（`backend/core/diamond.py`、`scheduling.py:463-479`）。渗透路径不走这里：启动由 `_pentest_bootstrap` 先跑一轮 LLM 规划，再派发。
3. **Member 干活**：首轮上下文注入 `assigned_intent` + facts + 任务契约（`context.py:466-519`）；之后每轮 `before_turn` 注入队友消息与黑板增量（`context.py:75-112`）。
4. **补方向**：Diamond 在图状态变化时用 `plan_next_intent` 补一个后续 Intent（`diamond.py`）；Member 不再上报难度报告，卡住时写一条新 Intent 或直接结束这次运行。
5. **派 helper**：策略只给"已有 1 个 solver"的题加 helper（`policy.py:360-376`）；`_ensure_helper_intent` 用召回方法库给方向，去重后建 intent 并 claim 给 helper，取不到就用固定互补契约（`scheduling.py`）。
6. **协作**：helper 产物落 `/workspace/shared/<member>/<task>/` + SHA-256 + 运行命令；消息先落 `competition_messages`，再 ZeroMQ 通知，`ReconSubscriber` 按 sequence 去重、游标 ack、可重放（`transport.py:407-519`、`sessions.py:75-139`）。
7. **收敛**：Member 写新 fact / 新 Intent → Diamond 再决定下一个 intent；全部 flag/目标完成 → 平台判题或证据复核。

**渗透路径对照（一句话）**：`_pentest_bootstrap` 先让 Diamond 跑一轮 LLM 规划（目标 / 工作项 / 意图），再按规划用 `dispatch_member` 派发最多 3 席；Member 不写 work，只执行被派发的 intent 并回写证据（`backend/core/orchestration/pentest.py`）。

**谁决定什么（面试官爱追问）**：
- **派谁**：CTF 是调度器（规则 + 价值密度）；渗透是 Diamond 的 LLM 规划轮（`dispatch_member`，最多 3 席）。
- **干什么方向**：CTF 是 Diamond 按图状态补 Intent、helper 用召回方法库（规则）；渗透是模型自由产出意图，但意图只能锚在已确认的事实/发现上。
- **怎么做**：两条路径都是 Member（模型）。

**已知的缝（主动说）**：helper 的方向是召回方法库的**快照**，不是实时黑板；CTF 路径 Diamond 仍是图状态驱动，不做秒级仲裁（`scheduling.py`、README:138）。改进方向是让 CTF 也像渗透那样，让 Diamond 每轮直接读只读 STATE 并规划/派发（渗透已落地：`backend/core/diamond_planner.py`）。

**"所以你没用任何框架？"——这么收**：图框架没用，现成 agent CLI 也没用；用的是自己写的、把状态放在 Postgres 的运行时。判断标准不是"流不流行"，是"能不能满足跨进程租约和会话重放"。（对方提的"字节那个"如果没听清，别硬猜名字，按"某图编排框架"回答即可。）

### 追加轮的三条口径提醒

1. **别说"Artex 没有隔离"**：它有 scope/审批/target gate/dial 时判定；没有的是容器边界。准确说法是"安全边界更细，但隔离粒度不同"。
2. **别说"Artex 靠模型自证完成"就完**：它有证据门控（拒收 `target_response`、要求 `observed`）。准确说法是"证据门控很严，但完成判定仍在 planner 手里，没有外部判题"。
3. **说"没用框架"时必须补"我们自己写的是 harness"**：否则听起来像"没有架构"。一句话版本："编排是手写的，模型只负责会话内的下一步。"

---

## 附：面试时可以主动抛的三个"钩子"

1. **"我们的完成判定分两种：平台判题和证据链。前者快但只在比赛里有，后者慢但可迁移。"**——直接把话题引到泛化性。
2. **"压缩不是把历史变小，是把历史换成索引；索引必须有预算，我们现在没有。"**——主动暴露缺陷，比被问出来好。
3. **"多 flag 题天然比单链题容易出成绩，这是榜单的结构性偏差。"**——这句能同时回答 B-2 和"榜单 vs 真实"两个问题。

## 附：可引用的代码位置（速查）

| 主题 | 位置 |
| --- | --- |
| CTF 唯一执行路径 / one-challenge run | `docs/ctf-mode.md:1-40` |
| 派席策略（价值密度 / sweep / assault / park） | `backend/competition/policy.py:103-196` |
| 派席执行 / primary / helper | `backend/competition/services/scheduling.py:323-672` |
| 会话复用（park → resume） | `backend/competition/repositories/assignments.py:50-99` |
| Diamond 题内拆解 / 增援 | `backend/core/diamond.py:90-200` |
| 平台分类与 flag 计数 | `backend/platform/tsecbench/adapter.py:362-423,600-631` |
| 平台题窗 / 实例复用 / hint 扣分 | `backend/platform/tsecbench/defaults.py:30-88` |
| 压缩 schema / 降级 | `backend/agent/compaction.py:9-16,58-121,206-238` |
| 压缩触发 / 校准 / 换人 | `backend/agent/runtime.py:477-521,523-611,686-711`；`backend/agent/context.py:42-156` |
| STATE 三档 | `backend/pentest/state_doc.py:1-16`；`docs/pentest.md:127-135` |
| never_block / denylist / guard | `docs/pentest.md:137-147`；`backend/pentest/guard.py` |
| 方法记忆脱敏 | `backend/memory/recall.py:28,43` |
| Member 上下文注入（park 交接 / rejected flag / 无步数预算） | `backend/members/execution/context.py:410-517` |
| Artex：planner/worker 闭环（事件驱动 + 前沿队列） | `ARTEX/server/engine.go:921-1183`、`ARTEX/agent/planner.go:469-571` |
| Artex：intent CAS 认领 / 租约心跳 / 过期回收 | `ARTEX/server/engine.go:1067-1119,1499-1506`；`ARTEX/db/exploration.go:1240-1324` |
| Artex：prove_goal 证据门控（observed / 非 target_response） | `ARTEX/agent/tools.go:1342-1377` |
| 运行时主循环 / 死循环检测 | `backend/agent/runtime.py:1233-1315,1294-1303` |
| 调度器线程 / 成员线程池 | `backend/core/orchestrator.py:46-74,118-173` |
| 无图框架 / 裸 HTTP 调用 | `pyproject.toml:10-25`；`backend/members/adapters.py:1054-1090`；`backend/competition/conversation.py:210-240` |
| 失效阈值（超时 / 重试 / rotate / park） | `backend/core/config.py:95-122`；`backend/members/execution/dispatch.py:275-326` |

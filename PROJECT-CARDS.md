<!-- deep-ptc:project-cards v1 next=R1,F8,Q1,T44 -->
# Project cards

> Maintained by Deep PTC in DeepSeek Harness: edit in a Deep PTC conversation, view 特点卡片 / Project cards.
> User-approved settings guide this project. Features and requirements are records that can be checked and corrected.

## Completed tasks / 已完成任务
<!-- card id=tasks kind=tasks rev=43 updated=2026-12-12T08:23:49.194Z -->

- **T1** [done] 逐条回答第 4–9 问：Artex 如何组织一次针对某网站的渗透及其自动化实现；自研 agent 框架与 Artex 的 — 追问 4–9 已成稿：面试稿第六章 Q33–Q38，含结论、file:line 依据、追问口径与三条夸张提醒；ARTEX 与 IPC 两侧证据均已抽查。 (12/04)
- **T2** [done] 判断 GitHub 仓库 Yean-Sec/StrikeAgent_AtkBrain-Flash 在 flag 提交被判 — 核实 StrikeAgent_AtkBrain-Flash：判错后有统计/展示/Supervisor 反制，但去重函数未接线，同一错误值可重复提交。 (12/04)
- **T3** [done] 把 StrikeAgent_AtkBrain-Flash 判错后的校验机制移植进 IPC_CTFAgent。 — 已移植判错校验：flag 统计、声明不成立判定、成员上下文拉黑清单、项目/竞赛双路径日志，以及已拒绝候选的入队闸门；11 项新增/回归测试全绿。 (12/06)
- **T4** [done] 删除 45 分钟软截止及其相关定义（整套），保留 attempts 列与渗透阶梯。 — 已整套删除 45 分钟软截止与退避重排，graph_idle 改为按 idle_plans 判死，配置/文档/测试同步；单元与数据库相关测试全绿。 (12/06)
- **T5** [done] 说明本项目 pentest（渗透）模式下两个 Member Agent 各自承担什么任务、是否开局就带着任务直接并行、任 — 已答清 pentest 席位分工：开局 1 席带规划 intent，第二席由 help/plan_next/verify 后生成；调度规划归 Diamond 纯函数策略，子任务规划归 Member 的 plan_work。 (12/07)
- **T6** [done] 对照上一轮就 IPC_CTFAgent 提的三个问题（两个 Member 各自任务、是否开局带任务并行、任务中的规划由谁 — 已按同样三问给出 ARTEX 设计：planner(LLM) 出 intent、N 个 worker(默认 3) 抢 frontier 并行执行、默认先规划后执行、seed_first_intent 才开局带任务。 (12/07)
- **T7** [done] 确认 ARTEX 的 goals 角色（LLM 目标分解）是否只在任务开头触发一次，还是运行期/重启恢复时也会再次触发。 — 已确认：ARTEX 的 goals LLM 角色只在任务 bootstrap 准入时跑一次；运行期加目标走 set_goals/UI API，重启恢复仅在 first_run_at=0 且无 goal 节点时重入。 (12/07)
- **T8** [done] 解释 IPC 的 assign_initial 是什么、它把什么交给第一个成员；真正的目标分解发生在哪一步、是不是 LL — 已答清 assign_initial：它是 Diamond 的启动交接方法（固定 intent 文本，不调 LLM、不拆目标）；目标在建题时确定性落库，任务拆解由第一席成员用 LLM 的 plan_work 完成，Diamond 再确定性转派。 (12/07)
- **T9** [done] 把 ARTEX 式 planner + goals 两角色集成进 Diamond，让 Diamond 变成 LLM 驱动 — Diamond 改为 LLM 规划+派发：planner/goals 合并、每项目 3 席、CLI/API/工具共用 dispatch_member、成员收回 plan、assign_initial 删除；934 条非 DB 测试 + 关键 DB 与进程级 E2E 全绿。 (12/08)
- **T10** [done] 把 docs/ 下受本次 Diamond LLM 化改造影响的文档同步更新到新架构。 — docs 已同步新架构（README 对照表、面试稿 Q2/Q3/Q16/Q17/Q38、pentest.md 配置行），残留检查 0 命中；并确认 ARTEX 的 intent 主要由 planner 的 add_intent 产生。 (12/08)
- **T11** [done] 说明 ARTEX 的子 Agent（planner/worker/mainagent/goals）在架构上是什么形式：进 — 已确认 ARTEX 子 Agent 是同进程 Go 结构体 + goroutine（agentcore 驱动），非独立进程/外部 CLI；工具在宿主机子进程执行，状态在 Postgres+transcript。 (12/09)
- **T12** [done] 阅读 https://mp.weixin.qq.com/s/40jX3mumbDkc8Tn01RMmkg 这篇微信公众号 — 已读完主文与所引《Less Than Nothing》，给出控制论线的深度解释（含两种控制论传统对照与折扣清单）。 (12/09)
- **T13** [done] 把「控制论 + 根基」(CyberRadix) 抽象成流程图。 — 已输出控制论抽象图与 IPC_Agent 流程图（PNG + 可重生成脚本），关键参数与代码位置均已核对。 (12/09)
- **T14** [done] 按仓库现有的 Dockerfile / build.sh 构建 IPC_Agent 的完整镜像（含运行所需的任务镜像，若 — 已构建 ipc-task:latest（core 档，6.47GB）：只含 pwn/web/pentest 工具与运行时，跳过 crypto/reverse/misc/ai；39 项核心工具与资源验收通过，9 项跳过项确认缺席。 (12/09)
- **T15** [done] 确认任务镜像是否基于 Kali、Kali 自带工具与字典是否真的可用，并说明当前镜像里工具/字典的实际来源。 — 已确认：镜像是 Kali Rolling 2026.4 最小 rootfs，无 kali-tools 元包、无 /usr/share/wordlists；工具为 Dockerfile 精选安装（609 包），字典为固定版本 SecLists 子集+rockyou（135MB）软链到 /workspace/wordlists。 (12/09)
- **T16** [done] 估算把预装渗透/web 工具换成 Kali 全量元包后镜像要多大（GB），并说明 ARTEX 的系统形态。 — 已实测 Kali 元包体积（headless 6.00/8.24GB、large 15.64/20.01GB、everything 32.45/37.57GB）并说明 ARTEX 运行时为 Debian 12 slim + Go 二进制 + PostgreSQL。 (12/09)
- **T17** [done] 停掉占用 8000 端口的进程，然后启动 ipc-agent（IPC_CTFAgent 应用）。 — 已停掉占用 8000 的旧 python 进程，起 compose Postgres（15432）+ 迁移，本机启动 uvicorn（PID 6800），/health 200、首页与 /projects 正常。 (12/09)
- **T18** [done] 解释渗透项目创建表单里 Objectives 与 Operation constraints 两个字段的含义、留空行为与 — 已解释表单两栏：Objectives→pentest.goals（留空回退 Goal，全部证明才完成），Operation constraints→pentest.constraints（注入 never_block/denylist）；Origin 同时作为 scope。 (12/09)
- **T19** [done] 说明渗透建题表单为什么需要 Objectives 字段、它是何时加入的（提交/日期）以及当时的动机。 — 已定位 Objectives 字段来自 2026-10-18 提交 7892046（渗透工作流 + TSecBench 多 flag 收尾），动机是独立渗透题没有平台判题、需要 goals 作为完成判据与规划锚点，且留空回退 Goal。 (12/09)
- **T20** [done] 说明 ARTEX 的 Agent 如何得知自己有哪些工具（工具目录/绑定、按角色工具集、工具 RAG、最终如何进入模型请 — 已梳理 ARTEX 工具暴露链路：代码层角色工具集→启动播种 tools 表→运行时 AugmentTools（可见性/MCP/skill、DB 绑定裁决、Tool RAG、panic 包裹）→agentcore.Options.Tools 以原生 schema 进模型请求。 (12/09)
- **T21** [done] 对比 ARTEX 与 IPC_CTFAgent 在工具暴露机制上的差异。 — 已完成 ARTEX vs IPC 工具暴露对比：IPC 为静态按类别工具表 + list_tools/get_tool/tool_search 元工具 + bash 调用，ARTEX 为 DB 工具目录 + 按角色绑定 + 可见性/延迟解锁 + Tool RAG。 (12/09)
- **T22** [done] 监测 IPC-Agent 当前正在运行的任务（项目/成员/进度），并解释日志为什么是分段记录的。 — 已优化页面卡顿与日志流量（3.3×），修复 timeline 渲染异常；启动 40s 排队属方案 C，按用户选择未做。 (12/09)
- **T23** [done] 说明渗透侧栏为什么没有记录，并把记录区改成 ARTEX 式「漏洞 + 风险等级」展示，同时去掉「目标」筛选。 — 渗透面板改为按风险等级展示发现，去掉目标筛选，并说明发现为 0 的原因。 (12/09)
- **T24** [done] 把渗透项目启动耗时从约 40 秒压到 10 秒内（席位充足时），不再让首轮 LLM 规划阻塞启动。 — 渗透启动从约 40s 降到 1.7-2.5s：确定性派发走内联，首轮 LLM 规划移到后台规划池，实测 26s 后补派额外席位。 (12/09)
- **T25** [done] 解释挂起后 resume 为什么是重新规划而不是沿用原进度。 — 查清 resume 实际走竞赛 run 启动（缺 pentest 特判）导致看似重来；底层的意图/工作项/观察其实都复用了。 (12/09)
- **T26** [done] 解释渗透关联图谱为什么没有连线，以及这个功能是否存在。 — 确认连线功能已实现（4 条规则），当前 0 条线是证据无 asset_id、无 finding/coverage、资产无 parent_id，且 fact/hint 永不建边。 (12/09)
- **T27** [done] 修复图谱结构性缺口（fact/hint 永远无边），并给 /resume 补上渗透特判。 — 图谱加意图枢纽与真实引用边（proj_151 从 0→5 条边），signature 局面；/resume 补渗透特判后不再建竞赛 run、1.56s 恢复。 (12/10)
- **T28** [done] 启动 IPC Agent 应用并确认可用。 — IPC Agent 已启动：/health ok、/projects 与首页 200、迁移版本 20261116_0021、无 startup_errors。 (12/10)
- **T29** [done] 用用户提供的 api_key、base_url、model 配置 Diamond 与 Member 的模型。 — diamond/member/member_backup 已切到 deepseek-flash-cyber@api.s0uthw1n6.top，健康检查与真实对话均 200，密钥已落盘未回显。 (12/10)
- **T30** [done] 列出前端表单输入框当前预填的 placeholder 文案。 — 已列出全站 12 处 placeholder；新建项目表单无 placeholder，仅 Hints 行为 "hint"。 (12/10)
- **T31** [done] 删除用户指定的 7 段前端文案。 — 7 段前端文案已删除，浏览器实测 DOM 中均已消失且无 JS 异常、配置面板布局正常。 (12/10)
- **T32** [done] 修掉 Member 卡片标题里的坏字符，并解释两个已停止项目的图谱为何仍不显示。 — 坏字符改为「·」；确认 proj_151 正常渲染（8 节点 5 边），proj_156/157 因停止前无资产/证据落板且 work 不建节点所以为空图。 (12/10)
- **T33** [done] 解释 proj_154 删除失败的原因并清理掉，同时说明日志里 REPORT 条目为何是整段代码。 — proj_154 因被我早前的 resume 实验包进 run 而被 409 拦截，已按外键顺序清理该 run 并删除项目；REPORT 是运行时拼接近期 observation 的停滞报告。 (12/10)
- **T34** [done] 确认停滞进展报告（short_task_stall）是否是遗留机制，并说明其中的「预算」具体指什么。 — 确认 short_task_stall 是 init 期短任务模型产物；预算=min(60,20)=20 步，仅 continuous=False（独立渗透项目）时生效。 (12/10)
- **T35** [done] 确认 ARTEX 是否存在「每步/每任务预算」机制，并与 IPC 的 20 步短任务对比。 — ARTEX 无每步预算，改为 agent 级 MaxTurns + 层级 token/turn 预算 + run_seconds，默认不限，触顶走 wrap-up。 (12/10)
- **T36** [done] 删除 report 功能并替换为 ARTEX 式预算收尾 — 已全量移除 Member 难度报告/停滞报告/难度校准/Diamond 按难度加派/广播 bump/竞赛 plan.reported 与前端 Reports 面板；预算改为 run 级 max_turns + member_settle_turns 收尾（只允许 conclude/intent/flag），结束记 exhausted；报告体系代码清零，ruff 全绿，非 DB 全量 937 passed、受影响 DB 模块全绿，应用运行态验证通过。 (12/10)
- **T37** [done] 调研 IPC 的 report 功能涉及的全部面（代码/工具/DB/API/前端/测试/文档），整理成清单后删除该功能， — report 功能已全量删除并替换为 ARTEX 式 run 预算 + wrap-up 收尾；代码/前端/文档同步，非 DB 全量 937 passed，受影响 DB 模块全绿，运行态验证通过。 (12/10)
- **T38** [done] 把 reports 表彻底收尾：导出历史行备份、去掉 schema.py 启动回放的建表语句、修掉迁移 0002 对该表 — reports 表已彻底删除：迁移 0022 DROP、schema 回放不再建表、0002 对新装库兼容、遗留导入器移除映射；历史 16 行已导出备份，升级与新装两条路径均验证通过。 (12/10)
- **T39** [done] 重新构建本地镜像（ipc-ctfagent:latest 与 ipc-task:latest），让 report/预算/ — 两个镜像已重建（ipc-task core 档 6.6GB、ipc-ctfagent 443MB），新代码与迁移已入镜像；未启动任何容器，构建脚本与镜像内容均已校验。 (12/11)
- **T40** [done] 确认 ipc-agent 是否还在运行，并核实本次会话期间是否用用户的 API key 发起过真实模型调用（给出日志与数 — 已确认：应用此前在跑（已由我停止，8000 端口已释放），并查明 Diamond 规划器用配置的 key 发起了真实模型调用；测试本身全部是 mock，无成员会话。 (12/11)
- **T41** [done] 修复 stopped 项目仍触发 Diamond 规划模型调用 — 调度层由 (running, created, stopped) 收紧为仅 running，执行层在调用模型前用 lifecycle.status 二次校验（非 running 记 diamond_pentest_plan_skipped 并跳过）；新增 4 条测试（stopped 不规划、stopped 不排队、created 不排队、running 仍正常规划）；pentest 40 passed、orchestration 48 passed、非 DB 全量 945 passed。 (12/11)
- **T42** [done] 修复 stopped（及非运行态）项目仍触发 Diamond 渗透规划模型调用的问题，避免空转烧 key。 — 已修复：Diamond 规划只在项目 running 时触发（调度层 + 执行层双重状态校验），stopped/created 项目零模型调用；新增 4 条测试，pentest 40、orchestration 48、非 DB 全量 945 全绿。 (12/11)
- **T43** [done] 阅读 Codex 会话记录 01a264f5-f854-7b80-a92a-34ab65e61c67，梳理其中对该项目已 — 已读完 Codex 会话并把在线引擎换成契约/观测/判断三层：新项目零 Fact/Intent、完成由判定门决定；26 项 foundation 测试与全量 1483 passed，Docker 容器验收通过。 (12/12)


## Implemented features / 已实现功能
<!-- card id=features kind=features rev=8 updated=2026-12-12T08:08:04.497Z -->

- **F1** flag 判错校验（移植 StrikeAgent_AtkBrain-Flash）：backend/core/flag_stats.py 统计 distinct verified/rejected；错旗≥2 且无正确旗判定“已拿到 flag”的声明不成立；成员上下文注入计数与拉黑清单；项目/竞赛路径记录 flag_claim_disproved；submit_flag_candidate 对已拒绝候选抛 FlagAlreadyRejected（API 409、成员侧转为工具错误）。
- **F2** 调度去时间片：删除 45 分钟软截止（per_challenge_minutes、park_candidates、park_backoff_minutes、_park_stalled_challenges 与退避重排）；竞赛题不再按时间 park，graph_idle 改为 idle_plans 达标即判死（不再要求 attempts≥2）；attempts/attempt_started_at 列保留但不再写入；渗透 10/25/40 阶梯与 reaped-idle 保留（F3 之后阶梯降为兜底）。park digest 与平台 hint 购买暂无调用方（能力保留）。
- **F3** Diamond 渗透模式改为 LLM 规划+派发（合并 ARTEX planner/goals）：backend/core/diamond_planner.py 每轮返回 JSON 动作（add_goal/plan_work/add_intent/dispatch_member/stop_member，≤12），经 PentestHooks 校验落库；边沿触发+30s 去抖+600s 心跳+硬底线，连续失败进入兜底窗口；每项目最多 max_members_per_project=3 席；派发共用 dispatch_member 服务，暴露为 POST /projects/{id}/pentest/dispatch 与 ipc dispatch；成员收回 pentest_plan_work 与规划提示，store 拒绝成员写 plan_work；删除 assign_initial，启动改 _pentest_bootstrap，阶梯降为兜底。
- **F4** F4 任务镜像支持 IPC_TOOLSET 构建档：full（默认，原完整镜像）| core（只装 pwn/web/pentest，跳过 crypto/reverse/misc/ai 层）。docker/member/Dockerfile 用条件层实现，跳过项在日志打印；镜像带 LABEL ipc.toolset；docker-compose 透传 IPC_TOOLSET；core 档显式安装 libcap2-bin 以保留 nmap setcap 修复。
- **F5** F5 report 功能删除 + ARTEX 式预算收尾：Member 不再有 report 动作、难度校准/抑制、Diamond 按难度加派与广播 bump，reports 表保留但停止写入；预算改为 run 级 max_turns（默认 0=不限），触顶进入 wrap-up（member_settle_turns 轮，只允许 conclude/intent/flag），结束状态 exhausted 并写 member_task_exhausted；独立渗透与竞赛统一无 20 步动作预算；意图/Flag/动作指纹迁到 members/execution/graph_actions.py。
- **F6** F6 reports 表彻底删除：新增迁移 20261210_0022 DROP TABLE；schema.py 回放不再建表（4 条 ALTER 与 CREATE TABLE 一并移除）；迁移 0002 用 to_regclass 探测，新装库跳过 reports 审计快照与标签回写；遗留导入器 scripts/migrate_legacy_data.py 移除 reports 映射。历史 16 行已导出到 data/exports/reports-backup-20261210.json。
- **F7** F7 在线任务引擎换为「契约/观测/判断」：backend/foundation 三层（foundation_contracts/items、observations、judgments）+ foundation_work 工作单元租约；新项目（API/平台导入/Ops/MCP）写契约不写 Fact/Intent；成员动作、平台回执与渗透记录转观测；完成由判定门决定（全部必需项 supported 才 solved/completed）；黑板写接口对 foundation 项目关闭；旧项目 engine=legacy 只读兼容。

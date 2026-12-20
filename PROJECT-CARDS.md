<!-- deep-ptc:project-cards v1 next=R1,F28,Q1,T92 -->
# Project cards

> Maintained by Deep PTC in DeepSeek Harness: edit in a Deep PTC conversation, view 特点卡片 / Project cards.
> User-approved settings guide this project. Features and requirements are records that can be checked and corrected.

## Completed tasks / 已完成任务
<!-- card id=tasks kind=tasks rev=91 updated=2026-12-20T16:47:48.595Z -->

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
- **T44** [done] 旧项目备份后彻底移除黑板引擎，系统只保留契约/观测/判断 — 备份已验证（53 张表 2700 行在原库/恢复库/JSONL 三处一致）；迁移 0024 清空旧项目与竞赛历史并 DROP 黑板六表；backend/blackboard 删除、新增 backend/projects 存储层；调度/成员/渗透/竞赛/Ops/MCP/前端全部改为工作单元+观测；全量 1399 passed（3 个并行负载偶发串行复跑全过）、ruff 与 JS 检查全绿；镜像重建 + 容器验收（建题 105ms、详情 39ms、列表 25ms）。 (12/12)
- **T45** [done] 重写并优化项目全部测试：整理测试代码，去重/合并/精简，提升可读性与可维护性。 — tests/ 按 14 个业务域重组（108 文件/1119 函数），剔除 20 个平台/镜像/自测文件；CI 改为无镜像的 lint+unit+integration；全量 1214 passed，覆盖率门槛通过。 (12/13)
- **T46** [done] 清理测试产生的文件（缓存、覆盖率、junit、pytest 临时目录等）与上次项目运行产生的运行记录（数据库与 data — 清理测试缓存与运行产物（36.27MB、71 项），清空 ipc 库 48 张运行表并重灌 106 条内置记忆，清 Docker review 容器/网络/旧卷；已汇报数据库内容与 3 个 compose 容器名。 (12/13)
- **T47** [done] 把应用镜像从 ipc-ctfagent:latest 改名为 ipc-agent:latest，并同步所有引用。 — 应用镜像改名 ipc-agent:latest、compose 项目改名 ipc_agent，同步 compose/测试 Dockerfile/ops 常量/TSecBench 手册；旧数据卷已迁移，容器与库验证健康。 (12/13)
- **T48** [done] 把三个容器名固定为 ipc-postgres、ipc-task-image、ipc-app（去掉 ipc_agent- — 三个容器固定为 ipc-postgres / ipc-task-image / ipc-app；已重建 ipc-postgres（healthy，15432），数据卷与库内容不变，手册同步。 (12/13)
- **T49** [done] 补齐 A05 剩余部分：判断保存与项目结论写入增加合约版本守卫，过期合约的 recompute 不得降低已持久化的 ju — A04 协作占用改为原子条件更新，A12 判定辅助函数一致化，A05 写回加合约版本守卫并禁止旧版本新增行；定向测试与真实容器浏览器验收均通过，文档已更新。 (12/13)
- **T50** [done] 补齐 codex 会话遗留并完成 SDK 迁移（P0–P7） — codex 会话缺口已收尾；工具执行/任务派发/渗透测试按 P0–P7 迁入 SDK，全量 1232 通过。 (12/14)
- **T51** [done] 测试与 CI 第二轮重构：全量 4m38s、非 DB 19.2s、覆盖率 92.72%/81.66% — 8 个业务域并行重写测试（108→72 文件、1232→1440 用例）并补齐 orchestration 层覆盖；数据库夹具改为 worker 级 schema 复用；CI 重写为 7 个 job、零镜像拉取。 (12/14)
- **T52** [done] 修复 park 收敛的 engine 租约判定，并在 D:\VSbuild 装好 MSVC 工具链 — parking.py 新增时间戳归一化，修掉活租约被当成无租约的 bug 并补真实数据库回归用例；本机装好 VS Build Tools（D:\VSbuild），cargo fmt/test 均通过。 (12/14)
- **T53** [done] 分发调研 IPC_CTFAgent 当前的具体架构，并深度确认项目目标。 — 13/15 阶段完成；报告、架构图、联网开关、UI 对齐修复全部交付 (12/15)
- **T54** [done] 抓取并读懂这篇文章里 CyberRadix 的架构：组件划分、数据流、阶段推进方式。 — CyberRadix(Cairn v2) 与本项目 pentest 模式：同为 Cairn/ARTEX 范式，但状态层已换成契约/观察/判定、闭环在编排层，非同类实现。 (12/15)
- **T55** [done] 读这篇被 CyberRadix 文章引用为“4 月已尝试引入控制论”的文章，提炼其中可落到编排层的控制论设计：控制对象、 — 编排层改造落地：CTF/Pentest 双提示词 + 意图状态机 + 反馈台账；测试全过并完成测试产物清理。 (12/15)
- **T56** [done] 清理仓库目录下与项目无关的残留文件（旧日志、QA 临时文件、覆盖率输出、临时脚本等）。 — 清理项目无关残留：删 A/B/C/E 共 3.17 MB，保留空目录、敏感项与备份。 (12/15)
- **T57** [done] 清除 experi/ 下除图片和 markdown 以外的测试文件（脚本、结果 JSON、日志、hints 等）。 — 清理 experi/ 非图片非 md 文件 163 个（0.73 MB），保留 11 张图片与 expri.md。 (12/15)
- **T58** [done] 在 Docker 构建/启动中增加 START_MODE 参数：ALL 启动两个模式并拉取全部预装工具；CTF 只拉取 (12/15)
- **T59** [done] 先关闭所有正在运行的 Docker 容器，然后以 Pentest 模式重新启动项目。 (12/15)
- **T60** [done] 以 experi/experi.md 中其他两个模式 + Agent 成绩为基线，完成一次迭代/消融实验：在 CVE-2 (12/15)
- **T61** [done] 用 Claude Code CLI 以 max effort 实测 ds-cyber 的 tok/s；按修正口径（比基线 (12/15)
- **T62** [done] 复核模式优化：基于 v7 的分析，实施可行的复核耗时优化（在 message 不再 terminal 的基础上继续），并 (12/15)
- **T63** [done] 把成员名占用从全系统统一改为每项目各自的 10 个名字池（per-project 命名空间）：不同项目可同时用同一个名字 (12/15)
- **T64** [done] 读完 IPC_Tsec 文档，明确本地模式测评的完整做法：入口、接入方式（API 接入）、凭证与 VPN、workflo — IPC 本地模式 bctf-2026 90 分钟运行完成：37 题并发 3，解出 15 题，错 FLAG→复核在真实运行中触发 3 次；文档 §19.9 已交付 (12/16)
- **T65** [done] 移除 TSecBench 适配器根据 flag 数量判断模式/类别的功能：删掉 flag_count>1 → pente — 已移除 flag_count→pentest 的类别启发式；平台 flag_count 在分派成员时注入 goal；测试通过并已部署 ipc-app。 (12/16)
- **T66** [done] 按 START_MODE（启动模式）决定派发：START_MODE=pentest 时 TSecBench 的 37 题 (12/16)
- **T67** [done] START_MODE=pentest 时 TSecBench 37 题统一走 Pentest 流水线：Diamond p (12/17)
- **T68** [done] 调研 GitHub 项目 Yean-Sec/StrikeAgent_AtkBrain-Flash 的兜底机制，聚焦作答错 (12/17)
- **T69** [done] 把 StrikeAgent_AtkBrain-Flash 的“图空转”“空回合/无活动卡死”“无进展催换方向”兜底机制移 (12/17)
- **T70** [done] 使用 Archify 的本地原生架构图工作流，梳理并绘制当前项目多个方面的架构图。 (12/17)
- **T71** [done] 按上一轮审计结论修正 IPC_Tsec/AGENTS.md，使其匹配当前 v13 仓库：路径、START_MODE 与模 (12/18)
- **T72** [done] 把 IPC_Tsec/AGENTS.md 改为只通过 START_MODE=pentest 启动，只保留 Pentest (12/18)
- **T73** [done] 在 IPC_Tsec/AGENTS.md 中新增要求：进行测试时，需要关闭模型访问外网的能力。 (12/18)
- **T74** [done] 使用用户当前浏览器，在后台打开并查看 https://tsecbench.zc.tencent.com/benchmar (12/18)
- **T75** [done] 在 IPC_Tsec/AGENTS.md 增加「通过 IPC 适配 TSecBench → 分发」SOP：从 IPC 面 (12/18)
- **T76** [done] 用用户提供的官方 key 配置 Diamond 和 Member（沿用当前 base_url、模型等非 key 设置）， (12/18)
- **T77** [done] 确认并终止占用 8000 端口的课程编排系统进程，释放 8000 端口。 (12/18)
- **T78** [done] 深入分析最近两次课程编排系统评测的日志，并与数据库中此前一次 helper+primary 架构的评测日志对比，解释成绩 (12/18)
- **T79** [done] 回答（1）ARTEX 的 planner 是怎么触发的，给出触发源、条件与源码依据。 (12/18)
- **T80** [done] 修复 worker 并发配置：按用户选择统一到 max_members_per_project=3，移除自动派发路径对 (12/19)
- **T81** [done] 按已批准的详细方案实施 worker 自主闭环并写 plan.md：持久 worker 拥有 Explorer/Plan — Worker-loop implementation and Docker acceptance complete. Final full PostgreSQL suite: 1548 passed, 10 skipped, exit 0 (881.00s); Docker worker-loop acceptance: 14/14 assertions; measured response ti (12/19)
- **T82** [done] 清理本次测试产生的临时产出文件，先给出候选清单表再执行删除。 — 已按用户确认的推荐范围清理 526 个测试产物文件（18,427,987 B，约 17.57 MiB），逐类复核目标不存在，正式验收记录与覆盖基线保留，.ruff_cache 按建议未动。 (12/20)
- **T83** [done] 按已确认范围追加清理 tmp、.ruff_cache 和审计文件。 (12/20)
- **T84** [done] 回答 docker-vendor 是什么，并盘点 SDK 里可删除的临时文件或没必要 push 到 GitHub 的文件 (12/20)
- **T85** [done] 清理 sdk/ 下确认的三个生成目录（sdk/target、sdk/.venv、sdk/dist），保留 sdk/.ca — 完成 SDK 三个生成目录清理、8 条 -style 及 28 个文件的注释引用清理，并用 359 项 pytest 与 Docker worker-loop 验收复核；19 个 scripts 用途在最终答复逐项说明。 (12/20)
- **T86** [done] 检查工作区里未被 Git 忽略的测试文件、tmp 文件、测试产出和敏感文件，并给出清楚处置结果。 (12/20)
- **T87** [done] 说明 PR #9「网关韧性」的实际改动：基于提交 f84f1dd 与合并 0ae3f91 的 diff，讲清行为、配置和 (12/20)
- **T88** [done] 将 PR #9「网关韧性」（f84f1dd，经 origin/main 0ae3f91）合并到当前检出的 foundat (12/20)
- **T89** [done] 对当前唯一失败的 ops_chat 前端检查按目前项目现有的日志逻辑做本地化改造，不恢复已移除的旧 entries 兼容 (12/20)
- **T90** [done] 优化 Docker 验收路径中 POST /projects、启动前 GET /workers 和启动到三个 Worke (12/21)
- **T91** [done] 清理当前工作区中本轮性能优化产生的测试产出、临时文件和缓存；不删除测试源码、正式文档、配置、用户数据和备份。 (12/21)


## Implemented features / 已实现功能
<!-- card id=features kind=features rev=29 updated=2026-12-18T17:53:35.418Z -->

- **F1** flag 判错校验（移植 StrikeAgent_AtkBrain-Flash）：backend/core/flag_stats.py 统计 distinct verified/rejected；错旗≥2 且无正确旗判定“已拿到 flag”的声明不成立；成员上下文注入计数与拉黑清单；项目/竞赛路径记录 flag_claim_disproved；submit_flag_candidate 对已拒绝候选抛 FlagAlreadyRejected（API 409、成员侧转为工具错误）。
- **F2** 调度去时间片：删除 45 分钟软截止（per_challenge_minutes、park_candidates、park_backoff_minutes、_park_stalled_challenges 与退避重排）；竞赛题不再按时间 park，graph_idle 改为 idle_plans 达标即判死（不再要求 attempts≥2）；attempts/attempt_started_at 列保留但不再写入；渗透 10/25/40 阶梯与 reaped-idle 保留（F3 之后阶梯降为兜底）。park digest 与平台 hint 购买暂无调用方（能力保留）。
- **F3** Diamond 渗透模式改为 LLM 规划+派发（合并 ARTEX planner/goals）：backend/core/diamond_planner.py 每轮返回 JSON 动作（add_goal/plan_work/add_intent/dispatch_member/stop_member，≤12），经 PentestHooks 校验落库；边沿触发+30s 去抖+600s 心跳+硬底线，连续失败进入兜底窗口；每项目最多 max_members_per_project=3 席；派发共用 dispatch_member 服务，暴露为 POST /projects/{id}/pentest/dispatch 与 ipc dispatch；成员收回 pentest_plan_work 与规划提示，store 拒绝成员写 plan_work；删除 assign_initial，启动改 _pentest_bootstrap，阶梯降为兜底。
- **F4** 任务镜像支持 IPC_TOOLSET 构建档：full（默认，原完整镜像）| core（只装 pwn/web/pentest，跳过 crypto/reverse/misc/ai 层）。docker/member/Dockerfile 用条件层实现，跳过项在日志打印；镜像带 LABEL ipc.toolset；docker-compose 透传 IPC_TOOLSET；core 档显式安装 libcap2-bin 以保留 nmap setcap 修复。
- **F5** report 功能删除 + ARTEX 式预算收尾：Member 不再有 report 动作、难度校准/抑制、Diamond 按难度加派与广播 bump，reports 表保留但停止写入；预算改为 run 级 max_turns（默认 0=不限），触顶进入 wrap-up（member_settle_turns 轮，只允许 conclude/intent/flag），结束状态 exhausted 并写 member_task_exhausted；独立渗透与竞赛统一无 20 步动作预算；意图/Flag/动作指纹迁到 members/execution/graph_actions.py。
- **F6** reports 表彻底删除：新增迁移 20261210_0022 DROP TABLE；schema.py 回放不再建表（4 条 ALTER 与 CREATE TABLE 一并移除）；迁移 0002 用 to_regclass 探测，新装库跳过 reports 审计快照与标签回写；遗留导入器 scripts/migrate_legacy_data.py 移除 reports 映射。历史 16 行已导出到 data/exports/reports-backup-20261210.json。
- **F7** 任务引擎彻底换成「契约/观测/判断」：backend/foundation 三层 + foundation_work 租约是唯一引擎；backend/blackboard 与 facts/intents/intent_sources/hints/agents/agent_links 六表删除，迁移 20261212_0024 清空旧项目与竞赛历史；backend/projects 提供项目存储层，成员席位由工作租约派生，复盘/回放改读观测；成员、渗透、竞赛、Ops/MCP 与前端全部改为写观测、领工作单元；旧数据只能从 data/backups 恢复。
- **F8** 测试分层与无镜像 CI：tests/ 按业务域分 14 个目录（foundation/scheduling/agent/members/memory/competition/pentest/ops/sandbox/core/api/persistence/contract/e2e）+ tests/support 共享夹具包与全局 client fixture；删除外部平台适配器、镜像/部署断言、CI 脚本自测共 20 个测试文件（测试函数 1274→1119）；CI 改为 lint + unit（-m "not postgres"）+ integration（runner 上 apt 安装 PostgreSQL，跑全量 + 分支覆盖率 + 覆盖率门槛）三个 job，全程不使用镜像、service container 或 compose；新增 test_platform_bridge.py 与 test_transport_contract.py 两个纯 stub 契约测试；Database.configure 与竞赛跨 run 的 advisory lock 按 schema 分片以支持并行测试。
- **F9** IPC SDK 0.1.0 接入：sdk/ 为独立 Rust workspace（ipc-types/ipc-context/ipc-model/ipc-storage/ipc-sdk + PyO3 绑定），PostgreSQL 持久化、三种远程模型协议加本地 mock；应用侧文本 token 估算改用 ipc_sdk.estimate_text_tokens，新增 backend/text_sdk.py 只读文本桥 legacy_text（只读已授权旧文本行，不查询不写库）；ipc-sdk 成为根项目硬依赖，Dockerfile 增加 SDK 构建阶段，CI 增加 sdk job 并以 Wheel 产物供 lint/unit/integration 使用；docs/testing.md 补充 Wheel 前置与 SDK 验证，docs/sdk-migration-scope.md 记录工具执行/任务派发/渗透测试的迁移范围。现有 /chat、HTTP 接口与网页契约不变。
- **F10** SDK v2 结构化回合层：ipc-types 增加 system/tool 角色与 tool_calls/tool_call_id（纯文本消息序列化仍为两字段）、RequestOptions（timeout 1-600s、max_output_tokens 1-65536）；ipc-context 投影保留 system 头、按整回合裁剪且工具结果与调用不可分；ipc-model 把 system 放进各协议原生槽位（chat messages / Responses instructions / Anthropic system）并明确拒绝工具部分（留给 P1）；ipc-sdk 增加 send_with_context/send_json_with_context 与 parse_json_object 围栏容错；迁移 002 把 schema_version 升到 2 并预留 turns.messages jsonb，CI 改为按序应用 migrations/*.sql。
- **F11** SDK 工具协议层（P1）：三协议工具 schema 编码（chat function.parameters、Responses parameters+strict:false、Anthropic input_schema）；tool_call 流式解析（chat 按 index 累积 arguments、Anthropic content_block tool_use + input_json_delta、Responses function_call 条目）；工具结果消息按协议编码（role=tool / function_call_output / tool_result）；Turn{text,tool_calls,usage} 与 send_tools/stream_tools（工具回合不入库，等 P2 与结果一起提交）；TextEvent 增加 tool_call。验证：Rust 单元测试 16 项、clippy 零告警、Wheel 测试 9/9。
- **F12** SDK 工具循环与结构化持久化（P2）：run_tools/run_tools_with_context（模型回合→调用→宿主执行→结果回填→下一回合）；相邻 parallel_safe 调用合并成组、单组上限、串行工具独占一组，结果按 provider 声明序落盘；terminal 工具在该组后停止；重复批次达阈值中止（SdkError::Tool）；ToolHandler 端口 + Python 同步回调桥（工作线程取 GIL）；ToolDefinition 增加 parallel_safe/terminal；一次交换把 assistant(工具调用)+工具结果+最终答复写入 turns.messages(jsonb)，prompt/reply 保留文本投影。验证：Rust 22 项、Wheel 10/10（含端到端循环与恢复）。
- **F13** SDK 回合层前置能力（P2b）：run_loop/run_loop_with_context 无存储循环（应用提供转录与同步执行器，SDK 只跑循环并返回 transcript，由应用写入自己的 agent_events，避免双写）；StreamChunk{Text,Reasoning} 与 TextEvent::reasoning 保留 thinking 流；Turn.truncated 覆盖 chat finish_reason=length、Anthropic max_tokens、Responses response.incomplete。验证：Rust 23 项、Wheel 11/11（新增无存储循环端到端用例）。
- **F14** Ops/Member 回合层切换到 SDK（P2b）+ 渗透规划器（P6 前移）：backend/ops/sdk_adapter.py 的 SdkConversationAdapter 接管两条路径的模型回合（agent_bridge 与 members/execution/native 组合它，模块名保留可被测试替换）；DiamondPlanner.plan 默认改用 SDK 的 turn_wire 做结构化输出（保留注入适配器与 mock 路径）；SDK 增加 ModelConfig.headers 支持网关自定义头（适配器暂未启用，等 Wheel 重建）。验证：tests/ops 67、tests/members 94、tests/competition 315、全量 1230 passed / 20 skipped，新增新旧适配器对照用例。
- **F15** SDK 派发影子账本（P3 SDK 侧）：迁移 003 把 schema 升到 3，新增 ipc_sdk.work_items（一item一行、状态机 open/claimed/done/dropped、租约字段）、observations（append-only、重复幂等）、judgments（判定 upsert）；存储与 Client/Python 绑定提供 shadow_work_item/shadow_observation/shadow_judgment/work_items。应用侧仍是唯一权威写入方，影子表只写不读，待一致性验证后再切读。验证：Rust 24 项、数据库契约 2 项、Wheel 13/13。
- **F16** SDK 派发租约原语（P4a）：迁移 004 把 schema 升到 4，work_items 增加 lease_expires_at，新增 engine_leases(scope_id,owner,epoch,expires_at)；Client 提供 claim_work_item（CAS+attempts）、heartbeat_work_item、release_work_item、expire_work_items、acquire_engine_lease（过期接管且 epoch+1 围栏）、renew/release_engine_lease。验证：Rust 24 项 + 数据库契约 3 项（双宿主竞争、错 token 拒绝、过期回收、epoch 接管）。
- **F17** SDK 派发决策纯逻辑（P4b）：ipc_sdk::dispatch 提供 RetryPolicy（退避阶梯 10/30/90/300、停滞 3 次转 180s defer）与 retry_delay、failure_action（Fatal 不重排 / Retryable 按阶梯 / Stalled 累计）、admit（容量准入）、plan_tick 与 plan_tick_for（应用给有序候选与跳过标记，SDK 只做准入并保持顺序）。验证：Rust 29 项（dispatch 新增 5 项）。
- **F18** SDK 席位交接原语（P5）：迁移 005 把 schema 升到 5，新增 seats(scope_id,seat_key,role,owner,epoch,session_ref,expires_at)；Client 提供 claim_seat（过期接管+epoch+1、session_ref 可选写入）、heartbeat_seat（owner+epoch 双条件）、handoff_seat（换人保会话、epoch+1 围栏旧 worker）、release_seat、seats。契约测试验证活席位不可抢、错 epoch 续不上、交接保留 session_ref、旧 worker 无法续租或释放。验证：Rust 29 项 + 契约 5 项。
- **F19** 渗透工具面的 SDK 验收（P7）：tests/pentest/test_sdk_tool_surface.py 用真实 PENTEST_TOOLS（10 个工具：pentest_board + 9 类操作，plan_work 按设计不进成员工具面）构造 SDK ToolDefinition，断言 JSON Schema 的 type/properties 完整保留，并通过假 provider 验证请求里 10 个 function.parameters 与工具调用返回的 arguments 逐字段一致。验证：tests/pentest 101 passed。
- **F20** 测试与 CI 第二轮重构（2026-12-14）：数据库夹具改为每个 xdist worker 只建一次 schema 并迁移到 head、用例间 TRUNCATE+单例行重置，全量 -n 4+coverage 从 12m52s 降到 4m38s、非 DB 子集 38.3s→16.5s（墙钟 19.2s）；tests 从 108 文件/1232 用例变为 72 文件/1440 用例（8 个域并行合并重写，补齐 orchestration mixin 直接覆盖），agent-core 覆盖率 81.43%→92.72%、competition 80.47%→81.66%；CI 重写为 sdk-wheel/sdk-verify/sdk-contracts/lint/unit/integration/required-checks，去掉 6 腿 sdk 矩阵阻塞与全部镜像拉取，lint 不再依赖应用安装。
- **F21** START_MODE 模式/启动优化（2026-12-15）：后端 normalize_start_mode 读 START_MODE（ALL/CTF/Pentest，大小写不敏感，空默认 Pentest）；/config 暴露 start_mode 与 workspace_modes；前端 x-show 隐藏不匹配的 CTF/Pentest 按钮与类别。compose 构建 ipc-task:<MODE> 并按 IPC_TASK_IMAGE 连接；成员镜像用 ipc-has ctf/pentest 分层装工具（misc 共享）。启动优化：schema 已 head 时跳过 Alembic 空转和 164 条 DDL 重放、CSafeLoader、异步 warm、DB min_size=1、compileall；交替 A/B 温启动 2.174→1.529s（−29.7%）。验证：全量 1499 passed；三模式 UI 与 Edge E2E 44 断言通过（Responses-only）。
- **F22** START_MODE 决定派发模式（v12，2026-12-16）：CompetitionService.start 读 current_start_mode() 写 run snapshot dispatch_mode；START_MODE=pentest 时 TSecBench workflow 的 challenge/project 强制 category=pentest（foundation goal 契约，不写 competition_assignments 席位），由 orchestrator foundation goal 派发，实例地址写入 contract scope；START_MODE=ctf（及无 dispatch_mode 的旧 run）保持 CompetitionRun primary/helper 与平台 flag verdict；无席位下 flag_submissions 经 queue_recovered_candidate(unseated) 建 unseated session 走 competition_submissions → 平台 submit；tests/competition/test_dispatch_mode.py 6 条 + tests/conftest.py autouse START_MODE=ctf 保既有套件基线。
- **F23** START_MODE=pentest 统一回 Diamond+foundation（v13，2026-12-17）：_tick 跳过 competition 分支改走 _tick_pentest；_build_pentest_board 纳入 running 的 pentest-dispatch competition 题（ctf competition 仍排除）；_competition_members 对 pentest dispatch 返回 None（去席位过滤，删 4 处 v12 bypass；effective category 用此判断）；create_project(policy_override) + ops._import 传 goals，assert_flag_compatible 对 competition-linked pentest 放行 submit_flag；context 直接读 competition_challenges.metadata 注入 flag_count；_sync_pentest_completed_projects 把 goal 结案 projects 同步为 challenge solved/停实例/stop project；_tick_pentest 级测试与 3-worker cap 测试、878 passed/3 skipped 回归。
- **F24** StrikeAgent 兜底移植（2026-12-17）：新增 backend/competition/stall_guard.py 与 RuntimeConfig 三阈值（empty_turn_limit=5、hang_streak_limit=2、no_progress_nudge_plans=3）。native 把 idle+steps=0+无图动作+空文本判为 empty_turn（stalled）而非 conclude；Orchestrator 连续空回合达 5 → 既有 rotate_stalled_seat 换席；watchdog cancel 档连续 2 次 → 轮换；idle_plans 到 3 写 policy plan+operator hint 催换方向，6 仍按 graph_idle 判死。新增 7 条测试；宽回归 194 passed，非 postgres 全量 934 passed，ruff 通过。详见 docs/design/strikeagent-stall-guard-adaptation.md。
- **F25** Worker 并发上限统一（2026-12-19）：删除 runtime.member_agents 字段（旧配置加载忽略）；_dispatch_foundation、dispatch_member、planner 同用 max_members_per_project（默认3）；旧配置与 4 open work→3 seat 的 DB 回归覆盖。
- **F26** Planner work→foundation 镜像（2026-12-19）：pentest plan_work 成功即经 foundation.pentest_bridge.ensure_work_item 建/复用 foundation_work（item_key=work记录id，delivery含work_id/goal_id/deliverable/priority）；dispatch同时解析整数id与work:<hash>、旧记录按需补桥；snapshot/prompt标明两个id域。
- **F27** 协议无关 transcript tool pairing（2026-12-19）：backend/agent/tool_pairs.py 识别 Chat/Responses/Anthropic；guard/cancel 提前退出为同批未执行 function_call 写 unknown output；dangling/normalize/bootstrap/compaction 覆盖 Responses function_call/function_call_output；terminal 后不写剩余 result 的既有契约不变。

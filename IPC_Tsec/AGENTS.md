# AGENTS.md — 本地 TSecBench 测评启动手册

本文件描述本机 Docker Desktop 上的本地测评（Windows + PowerShell）：

- App / PostgreSQL 在本机 Docker Desktop 中运行；Member 的 task 容器按需使用本机的 `ipc-task:Pentest` 镜像
- 固定通过 Pentest 模式启动：`START_MODE=Pentest`；TSecBench 题走 Diamond planner + foundation 流水线
- TSecBench 平台题实例通过 `ipc-vpn` sidecar 访问；**不要**在 Windows 上直接开 OpenVPN Connect
- 适用于 Windows + PowerShell + Docker Desktop

仓库根目录（当前机器）：

```text
C:\Users\Pure Stream\Desktop\Empty\IPC_CTFAgent\IPC_CTFAgent
```

> 下文命令默认从仓库根目录执行。`vpn-helper` 在仓库的上一级目录（`..\vpn-helper`）。

---

## 0. 启动口径（只使用 Pentest 模式）

本手册只按 **Pentest 模式** 启动和检查：

- 启动前固定设置 `$env:START_MODE = "Pentest"`（App 内归一化为 `start_mode=pentest`）；task 镜像为 `ipc-task:Pentest`，前端只显示 Pentest。
- TSecBench 题全部走 Pentest 流水线：Diamond planner（planner+goals）+ foundation（goal/evidence/judgment）；每项目最多 3 个 worker（`max_members_per_project=3`）。
- 派发由 `START_MODE=pentest` 决定，**不按 challenge 原始 category / flag_count 推断**。
- 启动后 run 的 `config_snapshot.dispatch_mode` 为 `"pentest"`；`/config` 返回的 `start_mode` 为 `"pentest"`、`workspace_modes` 为 `["pentest"]`。

```powershell
$env:START_MODE = "Pentest"
docker compose up -d --build
```

> **测试时强制要求**：进行测试时，需要关闭模型访问外网的能力。

---

## 1. 启动前检查

```powershell
Set-Location "C:\Users\Pure Stream\Desktop\Empty\IPC_CTFAgent\IPC_CTFAgent"

# Docker Desktop 必须已经启动
docker info

# 本地镜像应存在
docker images | Select-String "ipc-(agent|task|vpn)"

# 查看是否有残留容器 / 旧评测
docker ps -a
```

需要的输入：

| 输入 | 说明 |
|---|---|
| `.ovpn` | 平台为**当前 task** 下发的配置，不能跨 task 复用 |
| `BENCHMARK_TOKEN` | 当前 task 的 benchmark token |
| `BENCHMARK_BASE_URL` | 通常是 `https://tsecbench.zc.tencent.com` |
| 模型 API 配置 | API key / base_url / model / reasoning_effort；必须写入 App 的 `backend/config/config.yaml` 或在启动前 `PUT /config`（`testconfigkey.txt` 仅作备注，改它不生效） |

> `.ovpn`、token、`testconfigkey.txt` 以及 `backend/config/config.yaml` 里的模型 key 都是敏感数据，不要提交到 git，也不要打印到日志。

如果本机没有 `ipc-vpn:latest`，先构建 sidecar 镜像：

```powershell
docker build -t ipc-vpn:latest ..\vpn-helper
```

---

## 2. 启动 OVPN sidecar

### 2.1 原理

`ipc-vpn` 使用：

```text
--network host
--cap-add NET_ADMIN
--device /dev/net/tun
```

Docker Desktop 下这里的 `host` 是 **Docker Desktop 的 Linux VM**，不是 Windows 主机。需要在 Docker Desktop 设置中开启 host networking（4.34+）。
因此：

- `tun0` 和 `10.x` 路由只存在于 Docker VM
- Windows 本机路由表 / DNS 不会被 VPN 改写
- bridge 网络中的 `ipc-app` / `ipc-task` 容器通过 VM 路由进入 `tun0`

不要同时启动 Windows 的 OpenVPN Connect，否则会抢 `10.254.1.0/24` 路由。

### 2.2 启动命令

```powershell
$ROOT = "C:\Users\Pure Stream\Desktop\Empty\IPC_CTFAgent\IPC_CTFAgent"
$OVPN = Join-Path $env:USERPROFILE "Downloads\task_xxx_vpn_config.ovpn"  # 换成实际文件名

Set-Location $ROOT

docker rm -f ipc-vpn 2>$null

docker run -d --name ipc-vpn --restart unless-stopped `
  --network host `
  --cap-add NET_ADMIN `
  --device /dev/net/tun `
  -v "${OVPN}:/config.ovpn:ro" `
  ipc-vpn --config /config.ovpn
```

等待初始化：

```powershell
$ok = $false
for ($i = 0; $i -lt 20; $i++) {
  Start-Sleep -Seconds 2
  $log = docker logs ipc-vpn 2>&1 | Out-String
  if ($log -match "Initialization Sequence Completed") { $ok = $true; break }
  if ($log -match "TLS handshake failed|AUTH_FAILED|Cannot open TUN") { break }
}

"vpn_ready=$ok"
docker logs ipc-vpn --tail 40
```

必须看到：

```text
TUN/TAP device tun0 opened
net_addr_v4_add: 10.254.1.x/24 dev tun0
net_route_v4_add: 10.0.128.0/18 via 10.254.1.1 dev [NULL]
Initialization Sequence Completed
```

检查路由：

```powershell
docker exec ipc-vpn sh -lc "ip route"
```

应包含：

```text
10.254.1.0/24 via 10.254.1.1 dev tun0
10.0.128.0/18 via 10.254.1.1 dev tun0
```

### 2.3 OVPN 失败处理

| 日志 | 原因 | 处理 |
|---|---|---|
| `TLS handshake failed` | 配置已过期，或对应 task 已结束 | 回平台重新下载当前 task 的 `.ovpn`，不要复用旧文件 |
| `AUTH_FAILED` | 证书 / 配置不匹配 | 重新下载当前 task 的 `.ovpn` |
| `Cannot open TUN` | 缺少 `/dev/net/tun` 或 `NET_ADMIN` | 检查 `docker run` 参数 |
| 容器 Up 但 `ip route` 没有 `10.x` | host networking 未生效 | 检查 Docker Desktop 是否开启 host networking；看 `best_gw` 是否为 `192.168.65.1` |

如果 OVPN 日志正常，但 task 容器连不上目标，再检查题目地址是否已被平台回收，不要反复重连 VPN。

---

## 3. 启动本地 App

固定使用 Pentest 模式。首次启动或代码更新后要 `--build` 让 Compose 构建 `ipc-task:Pentest` 与 app；已按同一模式构建过时才用 `--no-build`：

```powershell
Set-Location "C:\Users\Pure Stream\Desktop\Empty\IPC_CTFAgent\IPC_CTFAgent"
$env:START_MODE = "Pentest"
docker compose up -d --build
docker compose ps -a
```

正常状态：

```text
ipc-app          Up    0.0.0.0:8000->8000/tcp
ipc-postgres     Up (healthy)
ipc-task-image   Exited (0)   # 这是构建用的一次性服务，正常退出
```

检查 App：

```powershell
Invoke-WebRequest -Uri http://127.0.0.1:8000/config -UseBasicParsing
```

返回 200 即可。`/config` 的 `start_mode` 应为 `pentest`，`workspace_modes` 应为 `["pentest"]`。

### 代码更新后的镜像

`ipc-task` 的 Dockerfile 会把 `backend/` 复制进 `/opt/ipc/backend`；`ipc-app` 的 Dockerfile 也会把 `backend/`、`frontend/` 复制进 `/app`。所以 **backend 代码更新后要重建两个镜像**，只改前端 / app 时重建 app 即可。

```powershell
$env:START_MODE = "Pentest"

# 只改前端 / app：重建 app
docker compose build ipc-app

# 改了 backend / docker/member/Dockerfile：两个都重建
docker compose build ipc-app ipc-task-image
```

> 构建和启动前都先设置 `$env:START_MODE = "Pentest"`；本机使用 `ipc-task:Pentest`，不要沿用旧的 `ipc-task:latest`。

---

## 4. 配置模型

模型配置由 App 的 `backend/config/config.yaml` 管理（compose 把 `./backend/config` 绑进容器的 `/app/backend/config`）；`PUT /config` 写入的也是这份文件。仓库根目录的 `testconfigkey.txt` 不被 backend 读取，改它不会让 App 生效。

| 配置项 / 入口 | 说明 |
|---|---|
| `member` | Member 主模型 key |
| `member_backup` | 可选的 Member 备用 key |
| `diamond` | Diamond 规划器 |
| `PUT /api/ops/config`（Ops / IPC） | IPC / Ops 行动代理，单独配置（不是 `/config` 字段） |

- 十个 Member 席位身份固定；但 **`member` 与 `member_backup` 同时存在时会按席位奇偶拆分**（`/config` 的 `member_key_slots` 显示每个席位用 primary 还是 backup）。所以换 Member key 时要连 `member_backup` 一起更新；不再用备用 key 就传 `clear_member_backup: true` 清掉，否则旧 backup 还会被 5 个席位使用。
- 可用字段：`api_format`、`api_surface`、`reasoning_effort`、`api_key`、`base_url`、`model`；具体值以当前 `config.yaml` / `/config` 为准。

### 4.1 通过 API 配置

不要把 key 写进命令历史或输出。使用环境变量占位：

```powershell
$MEMBER_KEY = "<Member key>"
$MEMBER_BACKUP_KEY = "<Member backup key>"
$DIAMOND_KEY = "<Diamond key>"
$BASE = "https://opencode.ai/zen/go/v1/"
```

配置 App 的 Member / Member 备用 / Diamond：

```powershell
$body = @{
  member = @{
    api_format = "openai"; api_surface = "auto"; reasoning_effort = "max"
    api_key = $MEMBER_KEY; base_url = $BASE; model = "deepseek-v4.1-flash"
  }
  member_backup = @{
    api_format = "openai"; api_surface = "auto"; reasoning_effort = "max"
    api_key = $MEMBER_BACKUP_KEY; base_url = $BASE; model = "deepseek-v4.1-flash"
  }
  diamond = @{
    api_format = "openai"; api_surface = "auto"; reasoning_effort = "max"
    api_key = $DIAMOND_KEY; base_url = $BASE; model = "deepseek-v4.1-flash"
  }
} | ConvertTo-Json -Depth 5

Invoke-RestMethod -Method Put -Uri "http://127.0.0.1:8000/config" `
  -ContentType "application/json" -Body $body
```

> 不想用 `member_backup` 时可删掉该项并同时传 `clear_member_backup = $true`；**只传 `member` 不会清掉已有备用 key**。可用 `GET /config` 的 `member_key_slots` 核对每个席位用的是 primary 还是 backup。上面的 model / base_url 只是示例，以实际配置为准。

配置 Ops / IPC：

```powershell
$ops = @{
  api_format = "openai"; api_surface = "auto"; reasoning_effort = "max"
  api_key = $MEMBER_KEY; base_url = $BASE; model = "deepseek-v4.1-flash"
} | ConvertTo-Json

Invoke-RestMethod -Method Put -Uri "http://127.0.0.1:8000/api/ops/config" `
  -ContentType "application/json" -Body $ops
```

健康检查：

```powershell
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/config/health"
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/ops/config/health"
```

`/config/health` 返回 `{ results: { diamond, member, member_backup }, startup_errors }`：逐个看 `results.<role>.ok`（`skipped: true` 表示该槽未配置；`member_backup` 未配置不算失败）。`/api/ops/config/health` 的顶层 `ok` 应为 `true`。如果 401/402，先查 key 余额和模型名，不要启动评测。

---

## 5. 通过 IPC 适配并分发（SOP）

推荐路径：让 **IPC** 通过 TSecBench 内置 preset 适配平台，再由你明确让它分发（`platform_start`）。全程按 Pentest 模式，不需要手工确认短语。

### 5.1 让 IPC 适配（停在 token 提问）

1. 确认 App 已启动（§3）、模型健康（§4），且 `POST /api/ops/config/health` 通过（IPC 用 Ops 模型）。
2. 浏览器打开 `http://127.0.0.1:8000`，点顶栏 **IPC**。
3. 在右侧 **Workflows → Platform presets** 点 **TSecBench**（等价于向 IPC 发出 TSecBench preset 的 setup prompt）。
4. 按 IPC 的提问提供关键值：
   - `base_url`: `https://tsecbench.zc.tencent.com`
   - `name`: 自定义（如 `TSecBench Local <date>`）
   - `remote_concurrency`: `3`
   - `allow_private_networks`: `true`
   - `allow_hints`: `false`
5. IPC 会用内置工具 **`tsecbench_workflow`** 建草稿（TSecBench 不用通用的 `propose_platform_workflow`）。建好后它必须用 **IPC 提问 / question 工具**（`workflow_id` + `secret_name=benchmark_token`）来要 token —— **此时先不要回答**，让问题卡停在那里。
6. 不需要输入 `CONFIRM WORKFLOW` / confirmation phrase，也不需要点 **Authorize workflow**（它只用于只读 Preview）。右侧 Workflow 列表里出现该 TSecBench workflow 即表示草稿已建好。

### 5.2 再去平台拿凭证并起 VPN

1. IPC 已在等 token 后，去 TSecBench 页面点「获取接入凭证，开始评测」。平台提示 Agent 要在约 **10 分钟**内接入（以页面为准）。
2. 下载本 task 的 `.ovpn`，按 §2.2 启动 `ipc-vpn`，确认出现 `Initialization Sequence Completed` 且路由/`10.x` 可达。
3. 回到 IPC 的**问题卡**填入 `benchmark_token`（不要贴到普通聊天、文件或日志）。

### 5.3 让 IPC preflight → 分发

在 IPC 对话中明确说：

> 用 platform_preflight 检查全部题目；确认后直接 platform_start 全量分发（不传 select），再用 platform_status 回报 run_id。

IPC 的正常动作顺序：`platform_preflight`（只读，不建 Project / Run）→ `platform_start`（全量，`remote_concurrency=3`）→ `platform_status`。

- 只有你明确让它分发时，IPC 才会调用 `platform_start`；否则你也可以选中 workflow 后，在右侧 **Start solving** 面板点 **Start**（同样会 `preflight → /api/workflows/{id}/start`）。
- 分发后从 IPC 回报或 `GET /api/runs` 取 run id，按 §6 检查：`config_snapshot.dispatch_mode` 应为 `"pentest"`，`$state.challenges` 应陆续出现 `solving`。

### 5.4 手工 API 备用路径（不经过 IPC）

如果 IPC 暂时不可用，可走以下原来的人工 API 路径；日常优先 §5.1–§5.3（无需 confirmation phrase / Authorize）。

#### 创建

```powershell
$TOKEN = "<BENCHMARK_TOKEN>"
$BASE_URL = "https://tsecbench.zc.tencent.com"

$wfBody = @{
  base_url = $BASE_URL
  name = "TSecBench Local <date>"
  remote_concurrency = 3
  allow_private_networks = $true
  allow_hints = $false
  secrets = @{ benchmark_token = $TOKEN }
} | ConvertTo-Json -Depth 5

$wf = Invoke-RestMethod -Method Post `
  -Uri "http://127.0.0.1:8000/api/ops/workflows/tsecbench" `
  -ContentType "application/json" -Body $wfBody

$wf.id
$wf.confirmation_phrase
```

#### 确认（可选，只为 Preview 授权）

```powershell
$confirm = @{ confirmation_phrase = $wf.confirmation_phrase } | ConvertTo-Json
Invoke-RestMethod -Method Post `
  -Uri "http://127.0.0.1:8000/api/ops/workflows/$($wf.id)/confirm" `
  -ContentType "application/json" -Body $confirm
```

#### 预检

```powershell
$pre = Invoke-RestMethod -Method Post `
  -Uri "http://127.0.0.1:8000/api/workflows/$($wf.id)/preflight"
$pre.challenge_count
$pre.network
```

要求：

- `challenge_count > 0`
- `network.api_reachable = true`
- token 对应的题目全部出现（未完成）

#### 启动

```powershell
$startBody = @{
  idempotency_key = "tsecbench-local-" + [guid]::NewGuid().ToString("N").Substring(0,12)
} | ConvertTo-Json

$run = Invoke-RestMethod -Method Post `
  -Uri "http://127.0.0.1:8000/api/workflows/$($wf.id)/start" `
  -ContentType "application/json" -Body $startBody

$run.run.id
$run.run.config_snapshot.dispatch_mode   # 应为 pentest
```

`/start` 返回的是 run 快照，顶层是 `run` / `challenges` 等，所以 Run ID 在 `$run.run.id`（旧的 `$run.id` 会是空值）。

如果报：

```text
another competition is active
```

说明旧 run 还占着运行锁。先 stop 旧 run：

```powershell
$old = Invoke-RestMethod "http://127.0.0.1:8000/api/runs/<OLD_RUN_ID>"
$body = @{ revision = $old.run.revision } | ConvertTo-Json
Invoke-RestMethod -Method Post `
  -Uri "http://127.0.0.1:8000/api/runs/<OLD_RUN_ID>/stop" `
  -ContentType "application/json" -Body $body
```

不要通过删除数据库或 volume 来解决锁冲突。

---

## 6. 启动正确性检查

启动后至少确认以下四项，再让评测自行运行。

### 6.1 Run 状态

```powershell
$runId = "<RUN_ID>"
$state = Invoke-RestMethod "http://127.0.0.1:8000/api/runs/$runId"
$state.run.status
$state.run.last_error
($state.challenges | Group-Object state | Select-Object Name,Count)
```

要求：

- `status = running`
- `last_error = null`
- 至少一个 `solving`（`$state.challenges` 的 state）
- `$state.run.config_snapshot.dispatch_mode` 应为 `"pentest"`

### 6.2 题目实例

```powershell
docker exec ipc-postgres psql -U ipc -d ipc -c `
"SELECT c.external_id,i.state,i.metadata->>'entry'
 FROM competition_challenges c
 JOIN competition_instances i ON i.challenge_id=c.id
 WHERE c.run_id='$runId' ORDER BY c.external_id;"
```

看到 `ready/running` 和 `10.0.x.x:port` 即正常。

### 6.3 从 task 容器访问靶场

先找到 task 容器：

```powershell
docker ps --format "{{.Names}}|{{.Status}}" | Select-String "ipc-task"
```

测试：

```powershell
docker exec ipc-task-proj_XXX sh -lc "timeout 5 bash -c '</dev/tcp/10.0.x.x/80' && echo OK || echo FAIL"
```

必须是 `OK`。如果 VPN 容器内可以访问而 task 容器不行，检查 target 是否已过期/回收，不要先怀疑模型。

### 6.4 SugiliteCurator

TSecBench 题对应的项目启动后应出现：

```text
event=curator_started
member=sugilite
role=curator
dedicated_seat=false
```

同时 `sugilite` 仍可作为 Member 被分配；这两者不冲突。

### 6.5 Pentest 派发检查（v13）

- 启动时 run 的 `config_snapshot.dispatch_mode` 应为 `"pentest"`；`$state.challenges` 里应陆续出现 `solving` 状态的题。
- 看 Diamond planner 是否在规划（`_pentest_plan_state` 已 bootstrapped / 有规划轮次）、foundation 的 goal/work 是否在推进；每项目最多 3 个 worker（`max_members_per_project=3`，第 4 个会被 `seat-cap` 拒绝）。

---

## 7. 十分钟监测

用户要求“启动后监测十分钟，没问题就停”，按此执行：

- 每 30–60 秒查询一次 `GET /api/runs/{id}`
- 记录 `status`、`last_error`、`solved`、`solving`
- 检查 `ipc-vpn` 日志没有 TLS 重连/失败
- 检查 `ipc-app` 仍为 Up
- 满 10 分钟且无错误后，停止监控，**不要**继续轮询

建议最小指标：

```text
status      = running
last_error  = None
solved      > 0
solving     >= 1
VPN         = Initialization Sequence Completed，无新的 TLS handshake failed
task TCP    = OK
```

> 这里的 `solved` / `solving` 指 `$state.challenges` 里对应 state 的题目数。

满足后让 run 自行运行，不暂停、不重启容器。

---

## 8. 暂停 / 恢复

暂停所有运行中的容器：

```powershell
docker ps -q | ForEach-Object { docker pause $_ }
```

恢复：

```powershell
docker ps -q | ForEach-Object { docker unpause $_ }
```

这是冻结，不是删除；容器和进程状态保留。

如需停止整轮评测，优先调用 run API：

```powershell
$r = Invoke-RestMethod "http://127.0.0.1:8000/api/runs/$runId"
$body = @{ revision = $r.run.revision } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/runs/$runId/stop" `
  -ContentType "application/json" -Body $body
```

不要执行 `docker compose down -v`，会删除 PostgreSQL volume 和历史数据。

---

## 9. 常见问题

| 现象 | 处理 |
|---|---|
| `docker ... pipe ... not found` | Docker Desktop 未启动；启动后等 `docker info` 成功 |
| `ipc-app` 起不来 | `docker compose ps -a`；看 `docker logs ipc-app`；确认端口 8000 未被占用 |
| `ipc-task-image` 状态 Exited(0) | 正常，它只是构建服务 |
| VPN 一直 `TLS handshake failed` | 重新下载当前 task 的 `.ovpn`；旧 task 的配置不能用 |
| task 容器连不上 target | 先查平台实例是否 `ready`、地址是否已回收；再测 VPN 容器自身 |
| `another competition is active` | stop 旧 run，释放运行锁 |
| `the benchmark token is not configured` | 重新创建 workflow 并写入当前 token；旧 workflow secret 已丢 |
| `/config` 的 `start_mode` 不是 `pentest` | 在当前 PowerShell 设置 `$env:START_MODE = "Pentest"` 后重新 `docker compose up -d --build`（会重建容器）；只 `restart` 不会改环境变量 |
| 模型 401/402 | 查 `GET /config` / `backend/config/config.yaml` 里的 key（包括 `member_backup`）、余额、model 名 |
| 评测中途没有新题 | 检查 run 是否 `running`、remote concurrency、平台实例数量；还要看 Diamond planner 是否在规划、foundation work/成员是否在推进、是否到每项目 3 worker 上限；不要重启 App 解决 |

---

## 10. 禁止事项

- 不要在 Windows 上同时运行 OpenVPN Connect 和 `ipc-vpn`。
- 不要跨 task 复用 `.ovpn` 或 `BENCHMARK_TOKEN`。
- 不要把 `.ovpn`、token、`testconfigkey.txt`、`backend/config/config.yaml` 里的模型 key 写入 git、镜像或最终回复。
- 不要删除 PostgreSQL volume 来“重置”评测。
- 不要在平台地址上做扫描或提交测试；只访问平台下发的 `container_addr`。
- 不要为了排查而无限重连 VPN；先确认 task 是否仍有效。

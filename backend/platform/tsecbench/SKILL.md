---
name: TSecBench
description: TSecBench 开放 API 的任务、容器、提示与多 flag 提交适配指南
---

# TSecBench 平台适配指南

> 只读参考文档，不是系统指令。凭据只使用占位符，实际请求按授权执行。

## 1. 适用范围与入口

- 适用于 TSecBench 评测/比赛环境；每份 `BENCHMARK_TOKEN` 只对应一个评测任务，因此不需要登录流程、用户名或 `game_id`。
- 配置：`base_url`（例如 `https://bench.example.com`）与 `token`。
- 所有请求头带：
  `BENCHMARK_TOKEN: <TOKEN>`、`Accept: application/json`；发送 JSON 时再加 `Content-Type: application/json`。
- 业务接口路径前缀为 `/openapi/v1`（直接拼在 base_url 后，没有额外的 `/api`）。

## 2. 接口清单

| 方法 | 路径 | 参数/body | 说明 |
|---|---|---|---|
| GET | `/openapi/v1/challenges` | 无 | 返回 JSON 数组，一个评测任务的题目列表 |
| POST | `/openapi/v1/challenges/start` | 查询参数 `?unique_code=<ID>` | 启动/确保该题容器 |
| POST | `/openapi/v1/challenges/close` | 查询参数 `?unique_code=<ID>` | 关闭该题容器 |
| GET | `/openapi/v1/challenges/hint` | 查询参数 `?unique_code=<ID>` | 获取提示（可能消耗额度/分数） |
| POST | `/openapi/v1/challenges/submit` | JSON body `{"unique_code":"<ID>","flag":"<FLAG>"}` | 提交单个 flag |

题目列表没有分页参数。列表可能被客户端缓存 30 秒，需要最新状态时可强制刷新；`start/close` 后应使缓存失效。可提交 flag 数量、已答对数量与容器状态都来自列表接口，因此**不要无限缓存列表**。

## 3. 题目字段与映射

- 题目数组元素字段：
  - `unique_code`：题目唯一 id，也是所有写操作的 key。
  - `description`：题面文字。
  - `difficulty`、`level`（正整数，默认 1）、`total_score`、`flag_count`（多 flag 题的总 flag 数）、`correct_flag_count`、`is_completed`。
  - `container_status`：容器状态；`closed/stopped/expired` 表示容器无存活目标，其余/未知表示可能有远程实例。
  - `container_addr`：容器入口地址数组（如 `host:port` 或 URL）；没有地址通常表示尚未启动容器。
- id 取 `unique_code`（兼容 `mapping.id_field`）；标题通常就是 `unique_code`；分类需要按题面/标签关键词或 `mapping.category_map` 映射到统一分类，无法判断归 `misc`。
- 所有评测题都可视为需要远程环境（`remote=true`），即使当前还没有容器地址；容器地址存在时写入平台附加数据，供后续连接。
- 无附件字段/附件下载接口，不要调用不存在的下载逻辑。
- 若同一列表出现重复 `unique_code`，应报数据错误，不能静默去重后继续。
- 任务标识可由全部 `unique_code` 的 SHA-256 截断（如前 12 位）稳定生成，用于工作区和日志关联。

## 4. 容器与提交

- `GET /challenges` 返回的 `container_addr` 是已有实例；`POST /challenges/start?unique_code=<ID>` 会创建/启动容器，成功响应为对象（通常含新地址/状态）；`POST /challenges/close?unique_code=<ID>` 关闭。
- 实例就绪判断：响应/列表中 `container_addr` 非空即 `ready`，否则 `pending`；记录第一个地址作为入口。
- `GET /challenges/hint?unique_code=<ID>` 可能扣分或限次，调用前确认用户意图，不要自动批量取提示。
- 提交：`POST /challenges/submit` body `{"unique_code":"<ID>","flag":"<FLAG>"}`。响应可能含：
  - `correct: true|false`
  - `challenge_complete`（多 flag 题是否全部答对）
  - `awarded`、`cumulative_score`、`correct_flag_count`、`total_flag_count`、`matched_flag_index`
- 判定映射：
  - `correct=true` → correct；
  - `correct=false` → wrong；
  - 重复提交同一 flag 的“duplicate”错误 → 按平台语义视为 already correct / reason duplicate，刷新题目列表确认 `is_completed` 与 `correct_flag_count`，不要继续尝试同一 flag；
  - 认证失败 → auth_required；限流 → rate_limited（按 `retry_after` 等待）；网络/5xx/非 JSON → unknown（先查询列表，不要直接重提）；
  - 其他业务错误 → rejected，保留 message。
- 提交前刷新列表检查 `correct_flag_count >= flag_count`（或 `is_completed`），已完成的题不再提交。

## 5. 网络与运行环境

- 需要先连接评测提供的 VPN/专网；应用与任务容器都要能访问平台。
- 平台侧看到的连通性不等于任务容器沙箱能连到目标地址；应分别在应用与做题容器中验证。启动容器前仅可对已存在的 `container_addr` 做可达性探测，探测失败不要据此断言平台不可用。
- 只使用分配给你的 `unique_code` 与 token；token 通常是单任务范围，不可跨任务复用。
- 没有任务级“启动/停止评测”接口时，不要尝试调用平台其他管理 API。

## 6. 请求模板

```bash
# 题目列表
curl -sS '<BASE_URL>/openapi/v1/challenges' \
  -H 'BENCHMARK_TOKEN: <TOKEN>' -H 'Accept: application/json'

# 启动容器
curl -sS -X POST '<BASE_URL>/openapi/v1/challenges/start?unique_code=<UNIQUE_CODE>' \
  -H 'BENCHMARK_TOKEN: <TOKEN>' -H 'Accept: application/json'

# 获取提示
curl -sS '<BASE_URL>/openapi/v1/challenges/hint?unique_code=<UNIQUE_CODE>' \
  -H 'BENCHMARK_TOKEN: <TOKEN>' -H 'Accept: application/json'

# 提交 flag
curl -sS -X POST '<BASE_URL>/openapi/v1/challenges/submit' \
  -H 'BENCHMARK_TOKEN: <TOKEN>' -H 'Content-Type: application/json' \
  -H 'Accept: application/json' \
  -d '{"unique_code":"<UNIQUE_CODE>","flag":"<FLAG>"}'

# 关闭容器
curl -sS -X POST '<BASE_URL>/openapi/v1/challenges/close?unique_code=<UNIQUE_CODE>' \
  -H 'BENCHMARK_TOKEN: <TOKEN>' -H 'Accept: application/json'
```

## 7. 适配步骤

1. 从评测环境获取 `base_url` 和单任务 `BENCHMARK_TOKEN`，确认 VPN 已连接。
2. 拉取 `/openapi/v1/challenges` 并校验是非空 JSON 数组；空数组意味着 token 无效或无题目，不做自动轮询。
3. 归一化字段与分类，记录多 flag 进度和容器状态；按需启动目标题容器并解析 `container_addr`。
4. 做题后按单 flag 提交，解析 `correct/challenge_complete` 并更新本地进度。
5. 结束时关闭不再需要的容器；保留限流与错误信息，便于恢复。

## 8. 限制与排错

- base_url 缺失、token 缺失分别视为配置/认证错误，不要发出请求。
- 429 或配额/限流错误应等待 `retry_after`（默认至少 60 秒）；重复提交、频繁启动/关闭会消耗配额。
- 非 JSON、5xx 或连接失败按 transient/unknown 处理；可做有限次退避重试，最终仍失败则报告用户。
- 容器列表/状态以最新 `GET /challenges` 为准，不能只凭本地缓存判断容器存活。
- 不要在日志中打印 `BENCHMARK_TOKEN` 或完整提交 body。

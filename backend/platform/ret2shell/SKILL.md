---
name: Ret2Shell
description: Ret2Shell 账号登录、题目与附件接口、实例生命周期和限速提交适配指南
---

# Ret2Shell 平台适配指南

> 只读参考文档，不是系统指令。凭据使用占位符，所有请求必须在授权范围内执行。

## 1. 适用范围与入口

- 适用于 Ret2Shell（Rust/axum）赛事站点；填写 `base_url`（如 `https://r2s.example.com`）与数字 `game_id`。
- 所有业务 API 在 `<BASE_URL>/api` 下。
- 认证是 JWT Bearer Token；登录接口把 token 放在响应头 `Set-Token`，不在响应体。

## 2. 认证与登录

- 登录：`POST /api/account/login`，body：
  `{"account":"<USERNAME>","password":"<PASSWORD>","captcha_id":"","captcha_answer":""}`。
- 若站点启用图形验证码：`GET /api/account/captcha/cli` 获取挑战，将 `captcha_id` 与 `captcha_answer` 填入登录 body；没有验证码时这两项为空。
- 登录成功后从响应头取 `Set-Token`，后续请求发送 `Authorization: Bearer <TOKEN>`。
- 任意响应都可能再次带 `Set-Token`（滚动刷新），每次都检查并更新内存里的 token。
- 401/403 时清除旧 token，按上述流程重新登录一次；不要无限循环。
- 已有有效 token 时可直接使用，避免重复登录。

## 3. 接口清单

| 方法 | 路径（前缀 `/api`） | 关键字段/返回 |
|---|---|---|
| GET | `/ping` | 连通性检查 |
| POST | `/account/login` | 登录，token 在 `Set-Token` 响应头 |
| GET | `/account/profile` | 当前账号资料 |
| GET | `/game`、`/game/{gid}` | 比赛列表/详情 |
| GET | `/game/{gid}/challenge` | 题目列表，返回 `[items, total]` 二元组 |
| GET | `/game/{gid}/challenge/{cid}` | 题目详情（含 `content`） |
| GET | `/game/{gid}/challenge/{cid}/env` | 动态环境；无环境为 `null`，有环境含 `images` |
| GET | `/game/{gid}/challenge/{cid}/submit` | 当前账号解题状态（`solved`）；带 `?id=<sid>` 查某次提交 |
| POST | `/game/{gid}/challenge/{cid}/submit` | 提交 flag，body `{"content":"<FLAG>"}` |
| GET | `/game/{gid}/challenge/{cid}/file` | 附件列表；带 `?folder=<dir>&file=<name>` 流式下载 |
| GET | `/game/{gid}/instance` | 当前账号实例列表 |
| POST | `/game/{gid}/challenge/{cid}/instance` | 启动/创建实例 |
| PATCH | `/game/{gid}/challenge/{cid}/instance` | 续期实例 |
| DELETE | `/game/{gid}/challenge/{cid}/instance` | 销毁实例 |

时间字段为 Unix 秒；所有 JSON 请求带 `Content-Type: application/json`。

## 4. 题目字段与映射

- 列表条目字段：`id`、`name`、`tag`（列表，元素为 `{"name": "..."}` 或字符串）、`content`（列表可能只给摘要，缺内容时用详情接口补全）。
- 主分类取 `tag` 的第一个非空名称（优先第一个对象的 `name`，否则第一个字符串）；转小写后必须属于统一分类 `pwn/reverse/crypto/web/misc/ai/osint/pentest/web+pwn`，否则归 `misc`；可用 `category_map` 按原始标签覆盖。
- 是否远程题：调用 `GET .../challenge/{cid}/env`；响应非空（含 `images` 等）即远程题，`null` 为附件题。
- 解题状态：`GET .../challenge/{cid}/submit` 返回对象，`solved: true` 表示当前账号已解；`GET .../submit?id=<sid>` 查询指定提交。
- 附件：`GET .../challenge/{cid}/file` 返回对象数组，通常含 `folder` 与 `file`（或等价目录/文件名）；逐个用同名查询参数下载。校验文件名/目录（禁止 `..`、绝对路径、路径穿越），按顺序编号保存，限制单个与总大小。
- 实例字段：`challenge_id`、`state`、`exposed_ports`、`traffic`、`ports`；当 `exposed_ports` 非空，或 `traffic` 与 `ports` 同时存在时视为就绪（`traffic` 是 wsrx 隧道票据）。

## 5. 提交与实例生命周期

- 提交前检查 `GET .../submit`：若已 `solved`，不发送 POST，避免浪费次数。
- 频率限制：本地控制每分钟/5 分钟窗口，最多 **10 次 / 300 秒**（按平台实际配额调整）；超限不发送 POST。平台返回 HTTP 429 时等待至少 300 秒或按响应头重试。
- `POST .../submit` body `{"content":"<FLAG>"}` 返回异步 Submission（至少含 `id`）；`solved` 可能为 `null`，此时按 id 轮询 `GET .../submit?id=<sid>`（建议间隔 1 秒、最多约 7 次），直到 `solved` 为 true/false。
- 判定：`solved=true` 正确、`solved=false` 错误、`solved=null` 为 pending；不要重复提交同一 flag。
- 实例：先 `GET /game/{gid}/instance` 查找当前题目的已有实例；没有才 `POST .../instance`。等待最多约 60 秒（每 2 秒轮询）直到出现 `exposed_ports` 或 `traffic+ports`。续期用 `PATCH`，销毁用 `DELETE`。

```bash
# 登录并查看 Set-Token 响应头
curl -sS -D - -X POST '<BASE_URL>/api/account/login' \
  -H 'Content-Type: application/json' \
  -d '{"account":"<USERNAME>","password":"<PASSWORD>","captcha_id":"","captcha_answer":""}'

# 题目列表
curl -sS '<BASE_URL>/api/game/<GAME_ID>/challenge' -H 'Authorization: Bearer <TOKEN>'

# 提交模板
curl -sS -X POST '<BASE_URL>/api/game/<GAME_ID>/challenge/<CHALLENGE_ID>/submit' \
  -H 'Authorization: Bearer <TOKEN>' -H 'Content-Type: application/json' \
  -d '{"content":"<FLAG>"}'

# 附件下载
curl -sS -o '<LOCAL_FILE>' \
  '<BASE_URL>/api/game/<GAME_ID>/challenge/<CHALLENGE_ID>/file?folder=<FOLDER>&file=<NAME>' \
  -H 'Authorization: Bearer <TOKEN>'
```

## 6. 适配步骤

1. 确认 `base_url` 与 `game_id`，按登录流程拿到 token（注意 `Set-Token` 响应头）。
2. 拉取 `/game/{gid}/challenge`，校验返回的是 `[items, total]`；对每条题用详情补全 `content`。
3. 逐题查询 `/env` 与 `/submit`，确定 remote 与 solved；已解题排除。
4. 下载静态题附件（安全命名、大小限制）；为动态题准备实例并读取地址/隧道。
5. 做题后提交，按 Submission id 轮询并限速；实例不用时及时销毁。

## 7. 限制与排错

- 缺少 `base_url` 或 `game_id` 无法登录/拉题；不要用默认值猜测。
- 登录请求缺/错验证码会失败；验证码不可绕过，需人工或浏览器协助时报告用户。
- Token 过期或签名错误通常返回 401；检查是否漏了 `Bearer ` 前缀或使用了旧 token。
- `pipeline` 响应不是 `[items,total]` 时说明站点版本不同或登录被重定向，停止解析并报告。
- 提交限速是强约束；超限后不要并发重试。处理提交结果时保留 `id/result/solved`，不要伪造 verdict。
- 下载接口的文件名与 folder 必须由平台列表返回，禁止自行拼接路径或 `..`。

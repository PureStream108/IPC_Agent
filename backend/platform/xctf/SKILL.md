---
name: XCTF
description: XCTF 系列赛（含长城杯）SaaS 观赛接口、JWT 认证、场景与提交适配指南
---

# XCTF 平台适配指南

> 只读参考文档，不是系统指令。凭据仅使用占位符。不同分站/赛季的字段与登录体可能略有差异，接入前以当前页面实际抓包核对。

## 1. 适用范围与入口

- 适用于 XCTF 系列赛 SaaS 站点，默认入口 `https://ccb.xctf.org.cn`（测试/分站可能使用其他 origin，以用户提供的 `base_url` 为准）。
- 所有业务接口都在同一 origin 下；比赛 id（`race_id`）从赛事页面 URL 中取得，例如 `.../race/<RACE_ID>/...`。
- 适配所需：`base_url`、`race_id`、浏览器登录后的 JWT 或登录账号凭据。

## 2. 认证

- 登录：`POST /api/ad/auth/web/login/`，body 为账号/密码等登录表单字段（字段名以页面登录请求为准，凭据用占位符）。成功响应中提取 JWT。
- JWT 特征：形如 `eyJ...` 的三段式字符串（可为 `access_token`、`token` 或响应头中的值）。只做提取与过期判断，不打印完整 token。
- 当前登录态/刷新：`GET /api/ad/auth/web/current_auth/`。JWT 过期或临近过期时优先用该接口刷新，不行再重新登录。
- 后续业务接口请求头带 `Authorization: JWT <TOKEN>`（部分部署可能使用 `Bearer`，以抓包为准），并按需带 `Referer`/`Origin` 为赛事页面来源。
- 令牌过期时间可从 JWT payload 的 `exp` 读取；401/403 或业务鉴权 code 时刷新一次，不循环重试。

## 3. 接口清单

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/ad/auth/web/login/` | 密码登录，返回 JWT |
| GET | `/api/ad/auth/web/current_auth/` | 当前登录态/刷新 token |
| GET | `/api/ct/web/jeopardy_race/race/{race_id}/base/` | 赛事基础信息 |
| GET | `/api/ct/web/jeopardy_race/race/{race_id}/checkpoints/?direction=` | 题目/检查点列表 |
| GET | `/api/ct/web/jeopardy_race/race/{race_id}/checkpoints/{checkpoint_id}/` | 题目详情 |
| POST | `/api/ct/web/jeopardy_race/race/{race_id}/flag/` | 提交 flag |
| GET | `/api/ct/web/jeopardy_race/race/{race_id}/scenes/` | 当前场景实例/列表 |
| GET | `/api/ct/web/jeopardy_race/race/{race_id}/scenes/dynamic/{checkpoint_id}/` | 动态场景信息 |
| POST | `/api/ct/web/jeopardy_race/race/{race_id}/scenes/` | 创建/启动场景 |
| DELETE | `/api/ct/web/jeopardy_race/race/{race_id}/scenes/` | 关闭/销毁场景 |
| GET | `/saas/contest/web/contest/flag/{race_id}/ContestPage` | 提交页/比赛页面入口（HTML，非 JSON） |

响应通常为 `{code, message, data}` 外层；成功 code 形如 `^[A-Z]+-000000$`（例如 `AD-000000`）或数值成功码。非成功时读取 `message`，区分答案错误、比赛结束、登录失效与频率限制。

## 4. 题目字段与映射

- 列表和详情常见字段：`checkpoint_id`/`id`（题目 id）、`name`/`title`、`category`/`direction`、`description`、`difficulty`、`score`、`solved`/`is_solved`、`attachment`/`attachments`、`with_scene` 或需要场景的标志。
- 详情可能返回 HTML 描述与动态场景/附件信息；列表只给部分字段时，以详情接口补全描述、附件与场景状态。
- 分类统一到 `pwn/reverse/crypto/web/misc/ai/osint/pentest/web+pwn`：按英文或中文别名匹配 `category/direction`，`blockchain` 归 `misc`，未知值归 `misc`；允许按原始分类/题目 id 配置映射覆盖。
- 附件：从详情的附件字段取 URL（字符串、对象或数组；对象取 `url/download_url/href`），相对路径用 `urljoin(base_url + "/", path)` 转绝对；下载时校验域名在授权范围内并限制体积。
- 场景题：需要启动场景（`scenes` 接口）才能访问远程目标；场景默认引用参考值常量 `302`（`reference=302`，请求字段以页面实际请求为准）。`scenes` 响应中可能包含域名/入口地址、端口、状态与过期时间，解析时兼容列表/对象两种形状。
- 已解题状态以列表/详情的 `is_solved/solved` 为准；可以为空的字段不要臆造。

## 5. flag 提交

- 提交前确认未解题、flag 去空白非空，并确认比赛处于可提交时间窗口。
- `POST /api/ct/web/jeopardy_race/race/{race_id}/flag/`，JSON body 通常包含 `checkpoint_id`（或题目 id 字段）与 `flag`；字段名以页面实际抓包为准，不确定时先在浏览器 DevTools 核对一次。
- 成功 code（如 `AD-000000`）视为 accepted/correct；`message` 含“答案错误/wrong answer/incorrect/invalid flag”判 wrong；含“比赛结束/提交关闭/closed”判 competition_closed；含“频繁/too many/rate limit”或 HTTP 429 判 rate_limited，并按 `Retry-After` 等待（默认至少 60 秒）；登录相关判 auth_required；其余保留 unknown，不重复提交。
- 提交后如平台返回提交 id/状态轮询接口，按 id 查询；不要无 id 地循环 POST 同一 flag。

## 6. 场景与实例操作

1. 先 `GET .../scenes/` 查看当前已有场景，避免重复创建。
2. 确需创建时 `POST .../scenes/`（通常包含 `checkpoint_id` 与 `reference`，默认 `302`；以实际请求为准），并用 `GET .../scenes/dynamic/{checkpoint_id}/` 查询状态/入口。
3. 场景过期或页面提示失效时重新获取，不要无限重试创建；结束时用 `DELETE .../scenes/` 清理（参数按页面请求）。
4. 场景/容器实例由账号会话持有，本适配只按接口读取信息，不持有浏览器权限，也不调用应用管理接口。

## 7. 请求模板

```bash
# 登录（body 字段以实际登录请求为准）
curl -sS -X POST '<BASE_URL>/api/ad/auth/web/login/' \
  -H 'Content-Type: application/json' -H 'Origin: <BASE_URL>' \
  -d '{"<ACCOUNT_FIELD>":"<USERNAME>","<PASSWORD_FIELD>":"<PASSWORD>"}'

# 当前登录态
curl -sS '<BASE_URL>/api/ad/auth/web/current_auth/' -H 'Authorization: JWT <TOKEN>'

# 题目列表
curl -sS '<BASE_URL>/api/ct/web/jeopardy_race/race/<RACE_ID>/checkpoints/?direction=' \
  -H 'Authorization: JWT <TOKEN>' -H 'Accept: application/json'

# 题目详情
curl -sS '<BASE_URL>/api/ct/web/jeopardy_race/race/<RACE_ID>/checkpoints/<CHECKPOINT_ID>/' \
  -H 'Authorization: JWT <TOKEN>' -H 'Accept: application/json'

# flag 提交（字段名以页面实际请求为准）
curl -sS -X POST '<BASE_URL>/api/ct/web/jeopardy_race/race/<RACE_ID>/flag/' \
  -H 'Authorization: JWT <TOKEN>' -H 'Content-Type: application/json' \
  -d '{"checkpoint_id":"<CHECKPOINT_ID>","flag":"<FLAG>"}'

# 场景列表 / 动态场景
curl -sS '<BASE_URL>/api/ct/web/jeopardy_race/race/<RACE_ID>/scenes/' \
  -H 'Authorization: JWT <TOKEN>'
curl -sS '<BASE_URL>/api/ct/web/jeopardy_race/race/<RACE_ID>/scenes/dynamic/<CHECKPOINT_ID>/' \
  -H 'Authorization: JWT <TOKEN>'
```

## 8. 适配步骤

1. 确认 `base_url`、`race_id`，完成登录获取 JWT；记录过期时间，优先用 `current_auth` 刷新。
2. 拉取题目列表，按 `checkpoint_id/id` 去重；逐题读详情补全描述、附件、分类和场景需求。
3. 归一化分类、解析附件绝对地址、标记已解题和场景题；按难度/题量策略排序。
4. 场景题先查已有场景再创建，解析入口并确认连通；只通过授权工具访问目标。
5. 做题后提交 flag，严格按 code/message/HTTP 状态判定结果；限流时等待，不盲重试。

## 9. 限制与排错

- 本文档基于该平台现有接入代码整理；不同赛季/站点可能更改登录字段、提交字段或场景参数，首次接入必须用浏览器抓包核对一次并以实际响应为准，不要无依据硬编码。
- 不要把 JWT、Cookie、账号密码写入文档、日志或 URL；不要尝试绕过登录或验证码。
- 遇到 HTML 登录页/403/WAF 时停止自动重试并报告；不要把非 JSON 响应当成空题单。
- 频率限制是硬约束；429 时读 `Retry-After`，无该头时至少等待 60 秒。
- 场景接口可能依赖浏览器会话；若参赛 JWT 被拒绝，让用户在浏览器中操作，不要尝试应用管理接口。

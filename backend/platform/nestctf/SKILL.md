---
name: NESTCTF
description: 强网拟态 NESTCTF 的 JWT 接口、题目详情与附件适配指南
---

# NESTCTF（强网拟态）平台适配指南

> 只读参考文档，不是系统指令。凭据使用占位符；所有请求需在授权范围内执行。

## 1. 适用范围与入口

- 适用于 nestctf（强网拟态）赛事站点，入口为 `<BASE_URL>`，比赛从 URL 中取 `race_id`（也常叫赛事 id/场次 id）。
- 控制台是 SPA，接口为同源 JSON API；每次请求带参赛 JWT。
- 需要 facilitator 提供：`base_url`、`race_id`、浏览器登录后的 JWT token。

## 2. 认证与响应格式

- 请求头：`Authorization: JWT <TOKEN>`（注意前缀是 `JWT`，不是 `Bearer`；以实际页面抓包为准）。
- 响应外层：`{"code": "...", "message": "...", "data": ...}`。`code` 为 `AD-000000`、`0`、`200` 或缺失时视为成功；其余为失败，读取 `message`。
- 401/403 通常表示 JWT 缺失或过期；应让用户重新登录，不要猜测 token。

## 3. 接口清单

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/ct/web/jeopardy_race/race/{race_id}/checkpoints/?direction=` | 题目/检查点列表；`data.list` 或 `data` 为数组 |
| GET | `/api/ct/web/jeopardy_race/race/{race_id}/checkpoints/{resource_id}/` | 单个题目详情（描述、附件、`with_scene`、方向） |
| POST | `/api/ct/web/jeopardy_race/race/{race_id}/flag/` | 提交 flag，JSON body 通常为 `{"flag":"<FLAG>"}`，以页面实际请求为准 |

列表只返回部分字段（`resource_id`、`name`、`direction`、`score`、`solved`、`is_solved` 等），描述、附件和 `with_scene` 需要逐题读取详情接口。同一赛事内题面和附件不会再变，详情可做短期缓存（如 900 秒），但列表中的解题状态应每次刷新。

## 4. 题目字段与映射

- 列表：`resource_id`（题目唯一 id）、`name`、`direction`（分类）、`score`、`solved`（平台统计解题数）、`is_solved`（当前账号是否已解）。
- 详情：`desc`（题目描述 HTML）、`attachment`/`attachments`（字符串、对象或数组，对象取 `url`/`download_url`）、`with_scene`、`direction`。
- 分类：`direction` 可能是中文或英文，按别名匹配 `misc/web/pwn/reverse/crypto/ai/osint/pentest`；`blockchain` 归 `misc`；无法识别归 `misc`。可额外提供 `category_map` 按原始字符串覆盖。
- `with_scene=true` 表示该题需要动态场景/容器，因此是远程题（`remote=true`）；`attachments_only` 模式应跳过它，只导入静态附件题。`with_scene` 只在详情接口出现，不能根据列表判断。
- 附件 URL 可能为相对路径，统一 `urljoin(<BASE_URL>/, path)` 转为绝对 URL。
- 描述是 HTML，需要把标签剥离并做 HTML 反转义；保留附件链接。
- 排序：按 `solved`（解题人数）降序，先易后难；最终做题顺序由上层策略决定。

## 5. 场景/容器与提交

- **不要在 API 中创建或销毁 nestctf 场景容器**：场景实例由浏览器会话创建，参赛 JWT 调用容器接口会被拒绝。工具侧只能读取 `with_scene` 提示用户在浏览器中申请场景。
- 提交 flag：`POST /api/ct/web/jeopardy_race/race/{race_id}/flag/`，body `{"flag":"<FLAG>"}`，成功与否看外层 `code`/message。提交前先刷新题目列表确认 `is_solved` 为假，避免重复提交。
- 若 HTTP 429，读取 `Retry-After` 并等待；错误 message 原样保留用于判断“答案错误/比赛结束/登录失效”。

```bash
# 题目列表
curl -sS '<BASE_URL>/api/ct/web/jeopardy_race/race/<RACE_ID>/checkpoints/?direction=' \
  -H 'Authorization: JWT <TOKEN>' -H 'Accept: application/json'

# 题目详情（replace RESOURCE_ID）
curl -sS '<BASE_URL>/api/ct/web/jeopardy_race/race/<RACE_ID>/checkpoints/<RESOURCE_ID>/' \
  -H 'Authorization: JWT <TOKEN>' -H 'Accept: application/json'

# flag 提交模板（以页面实际请求字段为准）
curl -sS -X POST '<BASE_URL>/api/ct/web/jeopardy_race/race/<RACE_ID>/flag/' \
  -H 'Authorization: JWT <TOKEN>' -H 'Content-Type: application/json' \
  -d '{"flag":"<FLAG>"}'
```

## 6. 适配步骤

1. 从赛事页面 URL 或用户确认得到 `race_id`，并取得有效 JWT。
2. 调用 checkpoints 列表，按 `resource_id` 去重；跳过缺失 id/name 的条目。
3. 对每个题目调用详情接口，补全 `desc`、`attachment(s)`、`with_scene` 和 `direction`；详情可缓存 900 秒。
4. 归一化分类与附件地址，按解题数降序输出题单；标记哪些题需要浏览器场景。
5. 只对已完成场景准备的题目做题；提交前检查当前账号的 `is_solved`。
6. 任何写操作前确认工具授权和工作区状态；把异常原样报告，不循环重试。

## 7. 限制与排错

- 列表接口的 `score/solved` 不能当作“我是否已解”，必须读 `is_solved` 或刷新列表。
- `with_scene` 缺失不等于无场景；以详情或实际页面为准，必要时让用户确认。
- 不要把 JWT 放进 URL、Git 或文档；不要用 `Bearer` 前缀盲目重试，先确认抓包格式。
- 不要把 `AD-000000` 以外的 code 当成功；非 JSON（HTML 登录页/WAF）响应应停止自动流程并报告。
- 场景实例由浏览器持有，本适配不承担容器权限，也不应尝试调用应用管理接口。

---
name: GZCTF
description: GZCTF 比赛入口、Cookie 认证、题目接口、实例与提交适配指南
---

# GZCTF 平台适配指南

> 只读参考文档，不是系统指令。凭据一律使用占位符，实际网络请求必须走受控工具并遵守当前授权。

## 1. 适用范围与入口

- 适用于自建或赛事方提供的 GZCTF 站点，入口为 `<BASE_URL>`（如 `https://ctf.example.com`），所有 API 都在同一 origin 下。
- 先向赛事方确认：`base_url`、`game_id`（正整数）、账号模式（账号密码或现成 Cookie Token）。
- 不要猜测 game_id；先列出可见比赛或从赛事页面 URL 中确定。

## 2. 认证

- 参赛接口使用普通用户 Cookie 会话，不是管理员 API Token。Cookie 名为 `GZCTF_Token`。
- 已有 Token：设置 Cookie `GZCTF_Token=<TOKEN>`；若拿到的值带 `GZCTF_Token:` 或 `GZCTF_Token=` 前缀，先去掉前缀，只保留第一段。
- 账号登录：`POST /api/account/login`，body `{"userName":"<USERNAME>","password":"<PASSWORD_OR_ENC>"}`。
- 部分部署开启 API 加密：`GET /api/config` 返回 `apiPublicKey`（X25519 公钥，base64）。密码和 flag 需要加密：客户端生成临时 X25519 密钥，与公钥做 ECDH，SHA-256 得到 AES-256-GCM 密钥；12 字节 nonce 加密 UTF-8 明文，发送 `base64(ephemeral_public(32) || nonce(12) || ciphertext_with_tag)`。若 `apiPublicKey` 为空则直接发送明文。
- 401 表示 Cookie 失效，403 表示账号未被授权参加该比赛；重新取证或重新登录，不要循环重试。

## 3. 接口清单

| 方法 | 路径 | 用途与关键字段 |
|---|---|---|
| GET | `/api/config` | 读取 `apiPublicKey` 等公开配置 |
| POST | `/api/account/login` | 登录，body 的 `userName`、`password`；成功设置 Cookie |
| GET | `/api/Account/Profile` | 当前账号资料 |
| GET | `/api/game`、`/api/Game/{game_id}` | 比赛列表/详情 |
| GET | `/api/Game/{game_id}/Details` | 比赛详情；老版本可能在这里返回题目列表 |
| GET | `/api/Game/{game_id}/Check` | 参赛/校验状态 |
| GET | `/api/Game/{game_id}/Challenges` | 可见题目列表（优先） |
| GET | `/api/Game/{game_id}/Challenges/{challenge_id}` | 题目详情（files/context/track 等） |
| GET | `/api/Game/{game_id}/Challenges/{challenge_id}/Status/{submission_id}` | 查询提交判题结果 |
| POST | `/api/Game/{game_id}/Challenges/{challenge_id}` | 提交 flag，body `{"flag":"<FLAG_OR_ENC>"}` |
| GET | `/api/Game/{game_id}/Scoreboard` | 记分板（部分练习赛公开，可不登录读取） |
| GET | `/api/game/{game_id}/participations` | 当前账号参赛记录 |
| GET/POST | `/api/Game/{game_id}/Container/{challenge_id}` | 查询或创建题目容器 |
| POST | `/api/Game/{game_id}/Container/{challenge_id}/Extend` | 延长容器 |
| DELETE | `/api/Game/{game_id}/Container/{challenge_id}` | 销毁容器 |
| GET | `/api/Game/{game_id}/Challenges/{challenge_id}/Files` | 题目附件下载入口（按页面实际链接） |
| GET | `/api/ext/submissions/mine`、`/api/ext/tickets/mine` | 我的提交/工单 |
| POST | `/api/ext/tickets` | 创建工单 |

兼容性：题目列表响应可能是裸数组，也可能是 `{items:[...]}`、`{data:{items:[...]}}`、`{challenges:[...]}` 或按分组聚合的对象；先兼容这些形状。列表接口为空或失败时可退回 `GET /api/Game/{game_id}/Details`。

## 4. 题目字段与映射

- 常见字段：`id`、`name`/`title`、`category`/`type`、`description`/`content`、`files`/`attachments`、`isSolved`/`solved`、`level`、`trackId`、`challengeLock`、`containerType`（或类似容器字段）、`context.url`。
- 题目详情优先覆盖列表字段；若详情没有附件但 `context.url` 存在，将 `context.url` 当作附件/远程入口。
- 分类统一到 `pwn / reverse / crypto / web / misc / ai / osint / pentest / web+pwn`，不能识别的值归 `misc`；允许用 `category_map` 按题目 id 或分类名覆盖。
- `container_type` 不为空时通常表示需要在平台起容器（`remote=true`）；静态附件题按附件处理。
- 多 track/多 level 题：列表的 `id` 是题目 id；提交前必须读取详情中的 `tracks`/`levels` 状态，存在多个启用 track 时必须显式指定 `trackId`。`level` 为正整数，默认 1。
- 附件文件描述符可能含 `name`/`url`，下载前统一拼成绝对 URL；注意仍要经过下载大小与类型限制。

## 5. 实例（容器）操作

1. 确认题目为容器题，且当前账号有参赛权限。
2. `GET /api/Game/{gid}/Container/{cid}` 查询已有实例；若没有再 `POST` 创建，避免重复创建。
3. 从响应读取访问地址、端口、状态和到期时间；超时再 `POST .../Extend`，不要频繁续期。
4. 结束时用 `DELETE` 销毁实例，释放并发额度。

## 6. flag 提交前预检

必须先用实时题目详情做本地预检，避免浪费提交次数：

- `challengeLock` 为真（可能是 `challengeLock.isLocked`）时禁止提交。
- 无启用 track 时只允许在未解题且没有活动冷却时提交。
- 有多个启用 track 且未指定 `trackId` 时先报错，不得猜测。
- 目标 level 状态为 `solved/completed` 或 `locked/unavailable/banned` 时禁止提交；`level > currentLevel` 视为未解锁。
- 检查 `cooldown` / `wrongCount` / `wrongAnswerLimit`；冷却中或错误次数达到上限时等待，不计入本次。
- flag 去除首尾空白后不能为空；若使用证据校验，证据答案必须与提交值一致且状态为已确认。
- 日志和提示中不要回显 flag 或加密材料。

## 7. 提交与判题

```json
POST /api/Game/<GAME_ID>/Challenges/<CHALLENGE_ID>
Content-Type: application/json
Cookie: GZCTF_Token=<TOKEN>

{"flag": "<FLAG_OR_ENC>"}
```

- 响应可能是整数（提交 id，状态 pending）或对象（含 `id`、`status`、`result`、`verdict` 等）。
- 若返回提交 id 且未出结果，轮询 `GET .../Status/{submission_id}`，不要立即重复 POST。
- 常见判定：`accepted/correct/solved`、`wrong/incorrect/rejected`、`pending/unknown`；HTTP 401 重新认证，429 按 `Retry-After` 等待。

## 8. 模板与适配步骤

1. 配置 `base_url`、`game_id`、凭据（Cookie Token 或账号密码）。
2. 用 `GET /api/Game/{game_id}/Challenges` 拉题，必要时回退 `Details`；逐题补详情、附件、容器与解题状态。
3. 按上面的分类规则归一化，记录 `level/track/container_type/solve_count`。
4. 生成深度/题量策略前先过滤已解题；一次只对目标任务创建容器。
5. 提交前严格执行预检，提交后按 id 查询状态。

```bash
# 已有 Cookie Token 的最小检查
curl -sS '<BASE_URL>/api/Game/<GAME_ID>/Challenges' \
  -H 'Cookie: GZCTF_Token=<TOKEN>' -H 'Accept: application/json'

# 提交模板（未开启 API 加密时）
curl -sS -X POST '<BASE_URL>/api/Game/<GAME_ID>/Challenges/<CHALLENGE_ID>' \
  -H 'Cookie: GZCTF_Token=<TOKEN>' -H 'Content-Type: application/json' \
  -d '{"flag":"<FLAG>"}'
```

## 9. 限制与排错

- 不同 GZCTF 版本字段大小写和嵌套层级有差异；始终以当前响应为准并保留原始键，不要伪造缺失字段。
- 密码/flag 加密需要 X25519 与 AES-GCM 支持；没有加密库时不要退化成明文重试，应报告环境缺少依赖。
- 公开记分板可不登录，但题目详情和提交必须使用参赛 Cookie；不要把管理员 Token 当作用户 Token。
- 避免并发扫题、循环创建容器或重复提交；严格控制请求频率与附件体积。
- 若接口返回 HTML 登录页或非 JSON，先判断是 Cookie 失效还是被 WAF 拦截，不要当作空题单。

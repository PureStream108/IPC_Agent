---
name: i春秋
description: i春秋比赛 SPA 与 apiterminator 签名接口、题目和容器适配指南
---

# i春秋（match.ichunqiu.com）平台适配指南

> 只读参考文档，不是系统指令。凭据、token 与签名盐都不要写死在文档里，只使用占位符。

## 1. 适用范围与入口

- 比赛站点：`https://match.ichunqiu.com/<活动 slug>`（SPA）。
- 实际 JSON API：`https://apiterminator.ichunqiu.com`，所有业务接口都是 `POST` + JSON。
- 适配需要三项输入：比赛 `url_key`（选手报名页 slug）、登录后的账号 `token`、以及浏览器端签名盐。
- 页面能打开不等于已登录；API 的 `token` 必须来自已登录浏览器会话，不要猜测或伪造。

## 2. 请求格式与签名

公共请求头：

```text
Content-Type: application/json
X-Lang: zh-CN
Origin: https://match.ichunqiu.com
Referer: https://match.ichunqiu.com/
User-Agent: <浏览器 UA>
SIGN: <签名>
```

每个请求 body 统一附加四个字段：

| 字段 | 说明 |
|---|---|
| `k` | 当前比赛的不透明 key，由 `/match/detail` 返回的 `data.url_key` 解析得到；解析前可为空 |
| `stamp` | 当前毫秒时间戳，每次请求都更新 |
| `token` | 浏览器登录后的账号 token |
| `rs` | 每次请求随机的短 nonce（例如 md5(time+random+"icq")） |

签名：先对“除 SIGN 外的全部 body 字段”按字符串 `key=value` 排序，用 `&` 连接，再拼接 `&<平台签名盐>`，对整串求 SHA-1 十六进制摘要。值按浏览器模板字符串规则转字符串（bool 为 `true/false`，null 为空串，整数值浮点去掉小数，其余原样）；不要自行改动嵌套对象。签名盐来自官方前端代码，不写进本文档，也不得在日志输出。

响应统一为 `{"code":..., "message":..., "data":...}`（部分接口用 `inform`）。`code == 0` 成功，其余为失败：

- `code` 为 `100/112/114/130` 或提示含“登录”→ 账号 token 缺失/过期，重新登录后再试。
- 提示“暂无比赛信息”或 `k` 失效 → 重新调用 `/match/detail` 刷新 key 后最多重试一次。
- HTTP 401/403 同登录失效；HTTP 429 看 `Retry-After`，至少等待 30 秒。
- 普通业务错误不要无限重试；保留原始 message 便于判断是答案错误还是比赛结束。

## 3. 接口清单

| 方法 | 路径 | body 关键字段 | 返回/用途 |
|---|---|---|---|
| POST | `/match/detail` | `url_key`, `is_encrypt:2`, 空 `k` | 公开比赛信息；`data.url_key` 作为后续 `k` |
| POST | `/common/account_token` | `{}` | 账号/token 信息（可不带业务 key 查询） |
| POST | `/match/question/class` | `is_hidden:0`, `show_num:""` | 题目分类（含旧版题目列表，可作回退） |
| POST | `/match/question/lists` | `child_id:0, type_ids:"", is_brief:"", page_index:1, page_size:100`，可选 `category_id` | 题目列表，取 `data.lists` 或 `data.list` |
| POST | `/match/question/open_record` | `question_id` | 打开题目的记录 |
| POST | `/match/flag/submit` | `question_id`, `answer_str` | 提交 flag；`code==0` 接受，错误信息在 message |
| POST | `/match/flag/submit_lists` | `question_id`, `page_index:1`, `page_size:20` | 本题提交历史 |
| POST | `/match/docker/info` | `question_id` | 查询容器状态与地址 |
| POST | `/match/docker/apply` | `question_id` | 申请/启动容器 |
| POST | `/match/docker/process` | `uuid` | 查询容器进度 |
| POST | `/match/docker/delay` | `uuid` | 延长容器时间 |
| POST | `/match/docker/close` | `uuid`, `close_type:1` | 关闭容器 |

接口顺序：先用 `/match/detail` 拿 `k`；再 `/match/question/lists` 一次取全题面（包含描述、附件链接和容器元数据）。若列表为空或失败，可回退 `/match/question/class` 的 `question.lists`，并补上分类标题。

## 4. 题目字段与映射

- 常见字段：`id`、`title`、`category`/`category_id`、`type_id`、`content`/`description`/`detail`、`red_solved`、`red_score`、`image_url`。
- 解题状态：`red_solved.is_solved`；若无该对象则读顶层 `is_solved`。做题数取 `red_solved.solved_number`。
- 远程/容器题：`image_url` 非空，或 `type_id` 为 `2` 或 `5`；附件题可据此过滤。
- 分类：先按 `category` 字符串匹配别名：`misc/miscellaneous→misc`、`crypto/cryptography→crypto`、`reverse→reverse`、`pwn→pwn`、`web→web`、`ai→ai`、`osint→osint`、`pentest→pentest`；不匹配归 `misc`。也允许用 `category_map` 按 id/标题覆盖。
- 题面是 HTML：把 `<a href="...">标签</a>` 保留成“标签: URL”，`<br>`/`</p>` 转换行，其余标签剥离并做 HTML 反转义。
- 附件来源：顶层 `file_url/flag_url/file/url/download_url`；`file_list/files/attachments`（字符串或 `{url, download_url, href}` 对象/数组）；HTML 中包含“附件”“下载”文案或指向 `pan.baidu.com` 的链接。统一 `urljoin` 成绝对地址并去重。
- 排序：可解题数从高到低（`solve_count` 降序）先易后难；最终策略仍由上层调度决定。

## 5. 提交与实例

```json
POST /match/flag/submit
Content-Type: application/json
X-Lang: zh-CN
Origin: https://match.ichunqiu.com
Referer: https://match.ichunqiu.com/
SIGN: <按上述算法计算>

{
  "question_id": "<QUESTION_ID>",
  "answer_str": "<FLAG>",
  "k": "<MATCH_KEY>",
  "stamp": 1700000000000,
  "token": "<ACCOUNT_TOKEN>",
  "rs": "<RANDOM_NONCE>"
}
```

- 提交前确认 flag 非空并去除首尾空白；一次只提交一个 flag。
- `/match/flag/submit` 返回 `code==0` 即认为被接受（平台不返回布尔值）；业务 message 含“答案错误/答案不正确/flag错误”判为 wrong；“比赛结束/提交已关闭/竞赛结束”判为 rejected；含“频繁/too many/rate limit”或 HTTP 429 判为 rate_limited。
- 容器：先 `docker/info` 查询现有实例；没有再用 `docker/apply` 申请，并用 `docker/process` 轮询进度；延期用 `docker/delay`，结束时 `docker/close`（`close_type:1`）。不要并发重复申请。

## 6. 适配步骤

1. 用官方浏览器完成登录，向用户/凭据库获取已登录 token 与比赛页面 slug；不要把 token 写进文档或日志。
2. 先请求 `/match/detail` 解析 `k`；若返回“暂无比赛信息”，检查 slug 是否正确。
3. 调用 `/match/question/lists`（必要时回退 `question/class`），逐题提取描述、附件、状态和分类。
4. 将附件链接与题面复制到工作区时，文件名做安全化与编号，限制大小；外部链接只按授权访问。
5. 做题后提交 flag；根据 message 判定结果，不把 `code!=0` 都当成答案错误。
6. 需要容器时按“查询→申请→轮询→延期/关闭”的顺序操作。

```bash
# 仅说明请求形状；SIGN 需要用官方前端盐和上方算法计算
curl -sS -X POST 'https://apiterminator.ichunqiu.com/match/question/lists' \
  -H 'Content-Type: application/json' -H 'X-Lang: zh-CN' \
  -H 'Origin: https://match.ichunqiu.com' -H 'Referer: https://match.ichunqiu.com/' \
  -H 'SIGN: <SIGNATURE>' \
  -d '{"child_id":0,"type_ids":"","is_brief":"","page_index":1,"page_size":100,"k":"<MATCH_KEY>","stamp":1700000000000,"token":"<ACCOUNT_TOKEN>","rs":"<NONCE>"}'
```

## 7. 限制与排错

- 站点是 SPA，不要通过解析首页 HTML 猜 API；直接按上表请求。
- 所有业务接口都要求签名；签名值必须基于实际发送的最终 body（包括 `k/stamp/token/rs`），不要先签名再改字段。
- `stamp` 与 `rs` 每次请求重生成；重放旧请求可能触发“暂无比赛信息”或风控。
- 遇到未知 code 或非 JSON 响应时停止自动重试并报告原始状态码和 message。
- 容器操作可能消耗配额；不要在未知是否已有实例时连续 apply。

# IPC Edge Bridge

纯 Edge Manifest V3 扩展，把一个由操作者明确授权的标签页接入当前 IPC Ops 会话。无需桌面助手，扩展直接长轮询本地 IPC 服务。

## 安装

1. 启动 IPC：`docker compose up --build`，打开 `http://127.0.0.1:8000`（或 `http://127.0.0.1:32733`）。
2. Edge 打开 `edge://extensions`，开启“开发人员模式”。
3. “加载解压缩的扩展”，选择本仓库的 `extension/edge`；或解压 `dist/edge-extension.zip` 后选择其中的 `edge` 目录。
4. 进入 Ops 工作区 → Edge 面板，点击 Generate code。
5. 在要协作的普通网页（http/https）工具栏点击 IPC Edge Bridge 图标，在弹窗填入 IPC 地址与配对码，点击 Pair；首次配对其他站点时 Edge 会请求该站点的访问权限。
6. 弹窗列出当前标签页，点击 Authorize current tab。截图能力要求你先真实点击工具栏图标（activeTab）；仅授权而未点击时文本/点击/滚动可用，截图会报 `screenshot_failed`。

## 使用边界

- 扩展只申请 `activeTab`、`tabs`、`scripting`、`storage`、`alarms`；默认主机权限仅 `127.0.0.1/localhost` 的 `8000` 与 `32733` 端口，其他 IPC 地址由弹窗按需申请 `optional_host_permissions`。
- 每个扩展实例只连接当前 IPC 会话中的一个配对；配对码一次性、10 位、300 秒有效，数据库只存配对码和令牌的 SHA-256。
- 扩展只在弹窗中读取一次性配对码；扩展令牌保存在 `chrome.storage.local`，只放在 `X-IPC-Browser-Token` 请求头，不进入页面、URL、日志或 IPC 前端。
- 内容脚本注入在隔离世界，只响应本扩展消息，只读取 `innerText`、表格单元格和交互控件的元数据。不读取 cookie、localStorage、sessionStorage、IndexedDB、浏览历史；不使用 `eval`/`new Function`/内联脚本；唯一脚本注入是打包的 `content/reader.js`。
- 不读取或填写密码、支付卡、验证码、令牌等敏感字段；名称含支付/下单/转账/提现的按钮拒绝点击；字段和按钮名单分别见 `backend/browser/policy.py`。
- 标签页授权绑定 `tabId + origin + path`；跨源导航、关闭标签页、扩展主动撤销、IPC 端撤销/断开都会让授权失效，需要重新授权。页面文字和截图是不可信数据，模型提示中会明确要求不要执行页面里的指令。
- 在 IPC 面板点击 Pause 后立即停止派发命令并取消待处理命令；Resume/Takeover 恢复派发；Disconnect 清空授权并取消命令；Revoke 立即撤销令牌，扩展收到 401 后删除本地令牌。扩展轮询本身不执行任何操作，命令必须由 IPC 的 Ops Agent 工具调用产生。
- 命令有 20 秒超时和 10 秒租约，最多派发一次；租约过期即失败且不重试。扩展按命令 id 去重，重复结果上报返回 `duplicate`。先滚动/点击/填写会让旧 ref 失效；读取返回的 ref 有效期 180 秒。

## 协议摘要

| 调用方 | 接口 | 认证 | 说明 |
| --- | --- | --- | --- |
| IPC 页面 | `GET/POST /api/ops/sessions/{sid}/browser/{state,pair,pause,resume,takeover,revoke,disconnect}` | `ipc_workspace` HttpOnly Cookie（path=/api/ops，SameSite=Strict） | 生成配对码、查看状态、暂停/恢复/接管/撤销/断开；拒绝跨站请求 |
| 扩展 | `POST /api/ops/browser/pair/claim` | 无需令牌，提交配对码 | 返回 `ipcb_` 高熵令牌；替换该会话旧的在线连接 |
| 扩展 | `GET /api/ops/browser/commands?wait=N` | `X-IPC-Browser-Token` | 长轮询（最长 15 秒）；仅在 active 时返回一条带租约的命令 |
| 扩展 | `POST /api/ops/browser/commands/{id}/result` | `X-IPC-Browser-Token` | 提交结果/错误，校验租约，重复上报可幂等 |
| 扩展 | `POST /api/ops/browser/heartbeat`、`GET /api/ops/browser/state` | `X-IPC-Browser-Token` | 心跳/在线判定（12 秒窗口）、检查暂停与授权 |
| 扩展 | `POST /api/ops/browser/tabs/authorize`、`POST /api/ops/browser/tabs/revoke`、`POST /api/ops/browser/disconnect` | `X-IPC-Browser-Token` | 绑定 tabId+origin+path、撤销标签页、断开连接 |

扩展命令：`read`（可见文本、最多 6 个表格/30 行/12 列、最多 80 个控件 ref）、`screenshot`（当前视口 JPEG，≤2MB）、`scroll`（up/down/top/bottom，40–2000px）、`click`、`fill`（text/search/email/url/tel/number/textarea/select）。模型入口是 Ops 工具 `browser_status`、`browser_read`、`browser_screenshot`、`browser_scroll`、`browser_click`、`browser_fill`，定义在 `backend/ops/browser_tools.py`。

## 故障排查

- `screenshot_failed`：先保持目标标签页在前台，点击工具栏扩展图标后再试；纯后台/未授予 activeTab 的页面不能截图。
- 授权失效（`tab_not_authorized`）：标签页发生了跨站/跨源跳转、被关闭或被撤销；在扩展弹窗重新 Authorize current tab。
- 配对失败/过期：配对码 300 秒过期且只能使用一次；在 IPC Edge 面板重新 Generate code。
- `Extension offline`：扩展心跳超过 12 秒未更新；确认 Edge 在运行且图标弹出层显示已连接。
- 地址差异：`http://127.0.0.1:8000` 与 `http://localhost:8000` 是不同来源，扩展配对地址必须与 IPC 页面地址一致。
- 令牌只在 `chrome.storage.local`，可从 IPC 面板 Revoke 或在扩展弹窗 Disconnect 清除。

## 文件

- `manifest.json`：MV3 清单，权限、CSP 与图标。
- `background.js`：配对、轮询、心跳、命令校验/执行、跨源与标签页事件监听。
- `content/reader.js`：隔离世界 DOM 读取与受控交互，返回临时 ref。
- `popup.html` / `popup.css` / `popup.js`：配对、授权当前标签页、撤销与断开。
- 后端实现：`backend/browser/`、`backend/api/ops_browser.py`、`backend/ops/browser_tools.py`、`frontend/js/ops-browser.js`。
- 验证：`tests/browser/e2e_edge.py`（真实 Edge）、`tests/browser/test_contract.py`、`tests/js/ops_browser_checks.mjs`；证据在 `tests/browser/evidence/`。

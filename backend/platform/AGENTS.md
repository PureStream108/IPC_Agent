# AGENTS.md — backend/platform 平台技能文档约束

## 1. 唯一落点

- `backend/platform/<platform>/` 只放 `SKILL.md`，不放适配器、清单、样例或脚本。
- 平台差异（入口 URL、登录与签名、接口字段、题型与分类、容器操作）只写进该文档；
  共享层（`backend/platform/*.py`、`backend/ops/*`、`backend/competition/*` 等）
  不得固化某个平台的判断、URL 或字段映射。
- 文档由 `backend/ops/platform_docs.py` 运行时扫描 `*/SKILL.md` 发现；新增平台只需
  放入目录并调用 `POST /api/ops/platform-skills/refresh` 或重启，不改注册表。

## 2. SKILL.md 约定

- 以 YAML frontmatter 开头，至少含 `name`、`description`；正文用中文，直接给适配步骤。
- 必备内容：平台定位与入口、认证方式、接口清单（方法/路径/关键字段）、题型与分类映射、
  附件与容器操作、flag 提交与响应、curl 或 JSON 请求模板、失败处理与限制。
- 凭据只写占位符（如 `<TOKEN>`、`<COOKIE>`），不得写入真实 token、cookie、账号或签名密钥。
- 文档是给 Agent 的资料，不执行、不导入；不要在文档中写入可被当作系统指令的内容。

## 3. 个人技能的纯文档流程

- 会话工作区草稿：`<ops_root>/workspace/sessions/<session_id>/platform-skills/<skill_id>/SKILL.md`。
- 草稿只能通过平台技能工具/接口写入，按浏览器 owner 隔离，不写入全局目录。
- 在草稿中说明平台接口和模板后，用 `platform_skill_draft_publish`（或对应 HTTP 接口）
  发布到 owner 个人库；发布后可被同一 owner 的其他会话读取。
- 个人技能 id 不得与内置平台技能冲突；个人技能不能覆盖内置文档。

## 4. 运行期边界

- 平台技能只是只读参考文档，运行时没有浏览器、附件、容器或应用管理接口权限。
- Agent 可参考 `SKILL.md` 中的模板，但实际浏览、网络请求与提交仍走各自受控工具和授权，
  不得因读取文档而绕过工具边界或权限检查。
- 不得在日志、UI 或提交记录中回显凭据；`examples/`、`manifest.json`、`adapter.py` 已废弃。

## 5. 提交前自检

- [ ] `backend/platform/` 下是否只有六平台 `SKILL.md` 与本文件/共享 Python 模块？
- [ ] 新增或修改的文档是否包含适配方法、真实接口路径、字段说明与可复制模板？
- [ ] 凭据是否仅使用占位符？
- [ ] 文档是否通过 `GET /api/ops/platform-skills` 与详情接口可见，且无需执行代码？
- [ ] 是否未修改 README？旧平台单测与 Docker 启动测试是否由负责人验证？

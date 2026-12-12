# 只读复盘验收

`GET /projects/{id}/review` 返回历史运行状态和独立的证据结论；`/review/export?format=yaml|timeline` 导出同一份投影。仅终态项目可读，未结束为 409、不存在为 404。旧 `/replay` 与 `/export` 未切换。页面开关是 `frontend/js/review-feature.js`，默认 `false`；设为 `true` 后刷新才会显示入口。开关不改变 API 权限。

没有新表、回填或执行器依赖。复盘读的是**当前留存的证据**，不是任意历史时点的账本。`supported` 表示在对应策略下留存记录支持结论，不表示复盘重新运行了任务。引用是项目内记录标识；非标准旧标识用 `ref-` 加标识 SHA-256 的前 16 位定位。没有可靠事件时间的记录进入 `unknown_time`。

## 首轮结果

在独立 Docker FastAPI 服务中挂载项目原版 graph router，以同一个 PostgreSQL 16 容器为底座，未启动在线 Agent。两个固定项目各含 10 或 10,000 条额外事实记录。每个端点预热 2 次、采样 30 次；`baseline.json` 和 `after.json` 保存每个响应的耗时（ms）、字节数、SQL 次数以及 p50/p95。SQL 次数包括显式事务配置，不包括连接池内部协议。

1 万条记录的新版 JSON p50/p95 为 103.06/120.80 ms，819,487 字节；新版 YAML p95 为 1,185.60 ms。两种规模的本地策略新版均为 5 条 SQL。小项目旧时间线导出 p95 为 26.914 → 30.382 ms（+12.9%），其余五组旧端点未超过 +10%。**首轮性能门槛未通过，入口保持关闭**。单轮结果不足以区分宿主机抖动与真实回退；发布前应在固定负载下交错运行基线和候选版本。

## 旧时间线导出的交错复测

只复测首轮越线的 `proj_001/export?format=timeline`。两套服务使用相同镜像、数据库、工作树和计时代码；基线只覆盖旧版 `backend/api/graph.py`（Git blob `e84b2135e580935ef2a59c0f1085f91ba7f714ae`）。Windows 客户端仍然为每次请求打开连接。每侧预热 20 次，按 ABBA 次序各采 300 次；检查响应正文哈希完全一致。完整请求记录见 `paired-timeline.json`。

| p95（ms） | 旧版 | 当前版 |
|---|---:|---:|
| 客户端端到端 | 30.470 | 31.497 |
| 应用中间件至返回响应头 | 7.399 | 7.322 |
| SQL execute 累计时间 | 4.316 | 4.117 |

同场端到端相差 **+3.37%**，原相对门槛为 +10%，本项复测通过。原始失败样本不删除；没有修改导出业务代码或上线开关。两次测量支持“首轮差异未稳定复现”，不能据此断定是 Docker、网络或数据库造成。此复测仅针对该项，不代表全部路由又测了一遍。其他端口可用 `python -m scripts.bench_review_pair result.json --baseline 18192 --candidate 18193` 复测，两个测试服务都须使用带三个计时响应头的压测夹具。

## 复跑（隔离环境）

使用空的、仅用于测试的 PostgreSQL 库；不要指向业务数据。先运行 `alembic upgrade head`。Docker 组合文件 `docker-compose.e2e.yml` 的 `e2e-postgres` 服务提供这个依赖。将仓库只读挂载到应用容器，设置 `IPC_DATABASE_URL` 指向测试库，设置 `IPC_REVIEW_BENCH=1`，以 `python -m uvicorn scripts.bench_project_review:app --host 0.0.0.0 --port 8000 --no-access-log` 运行，将端口映射到 `127.0.0.1:18091`。采样命令：

```text
python -m scripts.bench_project_review baseline-run.json
python -m scripts.bench_project_review candidate-run.json --new
```

基线须使用修改前的 graph router，在同一环境上采集。集成测试设置 `IPC_TEST_DATABASE_URL` 后运行 `python -m pytest --require-postgres tests/test_project_review.py tests/test_review_legacy.py`。只读角色测试会在隔离 schema 内授权，需要允许测试账号创建临时角色。浏览器测试是 `tests/test_project_review_ui.py`，可用 `IPC_TEST_CHROMIUM` 指定本机 Chromium 系浏览器。

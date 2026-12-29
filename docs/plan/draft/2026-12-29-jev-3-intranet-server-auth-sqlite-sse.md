# JEV-3 需求规格（FRD）与实施计划：内网登录鉴权 Web 服务底座、SQLite 测试运行库与实时 SSE 事件流

- **Issue**: `JEV-3` (`feat(server,auth): 实现内网登录鉴权 Web 服务底座、SQLite 测试运行库与实时 SSE 事件流`)
- **日期**: 2026-12-29
- **目标仓库**: `ZenWayne/jev-ultrafast`（base: `main`，严禁向上游 `browser-use/jev-ultrafast` 发起 PR，严禁修改 `/home/wayne/tools/video_maker` 或其他业务仓库）
- **上游依赖**:
  - `JEV-1`（commit `aa91c63`：`ManagedChromium`、`CDPClient`、`TelemetryCollector`、`profiles.py` 存储态管理、`fixtures.py`）
  - `JEV-2`（commit `2e61973`：双模决策引擎 `resolve_choice_backend` / `choose`、长异步等待与超时预算 `Agent`、独立终态断言 `validate_verifier_rules` / `verify_browser` / `Agent.verify()`）
- **`needs_design`**: `false`
  - **理由**：本单仅构建纯后端内网 Web 服务底座（`jev_ultrafast/auth.py`、`store.py`、`runner.py`、`server.py` 及 `profiles.py` 列表/删除扩展与单元测试 `tests/test_intranet_server.py`），不涉及任何前端页面、UI 组件、视觉布局或交互原型设计（Web 指挥台前端页面明确归属 `JEV-5`）。Gate 1 审批通过后可直接进入 `04-Dev`。

---

## 一、背景与目标

上游 [`jev_ultrafast/demo.py`](../../../jev_ultrafast/demo.py) 存在以下限制，无法作为内网团队共享的端到端浏览器测试平台后端：

1. **仅限本机回环**：硬编码监听 `127.0.0.1:8766` 且强校验 `Host == 127.0.0.1:8766`，无法通过局域网、Tailscale 或本地 K3s NodePort 访问。
2. **无登录鉴权与 SSRF 防护**：无账号密码会话鉴权、无登录限流、无受测目标 URL 白名单与云元数据地址阻断机制。
3. **无持久化与后台状态机**：内存中仅维护单个全局 `AGENT`，刷新或重启即丢失历史；不支持任务排队、运行中暂停/恢复/单步调试/取消、历史截图帧回放及实时 SSE 事件推流。

本单交付安全可控的**内网 Web 服务底座**，保持标准库优先（零新增重型 Web 框架依赖，基于 `http.server.ThreadingHTTPServer` 与 `sqlite3`），同时完整保留现有 [`jev_ultrafast/demo.py`](../../../jev_ultrafast/demo.py) 与 `jev` CLI 入口的向后兼容性。

### 非目标（Non-Goals）

- 不实现新版前端指挥台页面、登录表单 UI 或实时画布交互组件（归属 `JEV-5`）。
- 不内置 `video_maker` 业务环境配置与测试指令模板库（归属 `JEV-4`）。
- 不替换或破坏现有 [`jev_ultrafast/demo.py`](../../../jev_ultrafast/demo.py) 的本机 Demo 行为与 `tests/test_agent.py` 现有测试契约。
- 不在单元测试中启动真实付费模型调用或依赖外网连接。

---

## 二、功能需求与接口契约（FRD）

### 2.1 内网绑定、登录会话鉴权与 SSRF 闸门（`jev_ultrafast/auth.py`）

#### 1) 环境变量与启动保护

| 环境变量 | 说明 | 默认值 |
| --- | --- | --- |
| `JEV_BIND_HOST` | HTTP 服务监听地址 | `0.0.0.0` |
| `JEV_PORT` | HTTP 服务端口 | `8766` |
| `JEV_ADMIN_USERNAME` | 管理员登录用户名 | `admin` |
| `JEV_ADMIN_PASSWORD` | 管理员登录密码（服务端常驻校验，绝不回显） | 空（触发启动保护） |
| `JEV_AUTO_GENERATE_PASSWORD` | 设为 `1`/`true` 时在未配置密码情况下自动生成首启一次性高熵口令（`secrets.token_urlsafe(24)`）并仅打印一次到启动日志 | `false` |
| `JEV_SESSION_SECRET` | HMAC-SHA256 会话签名密钥（未设置时进程启动随机生成 32 字节密钥） | 随机生成 |
| `JEV_SESSION_TTL_SEC` | 会话有效期（秒） | `86400`（24h） |
| `JEV_COOKIE_SECURE` | 强制给会话 Cookie 添加 `Secure` 属性（或配合 `JEV_TRUST_PROXY=true` 时按 `X-Forwarded-Proto: https` 自动附加） | `false` |
| `JEV_TRUST_PROXY` | 是否信任反代头（`X-Forwarded-For` / `X-Forwarded-Proto`）用于限流 IP 与 `Secure` 判定 | `false` |
| `JEV_TARGET_ALLOWLIST` | 受测目标 URL 白名单（逗号分隔域名、通配域名、IP 或 CIDR） | `127.0.0.1,localhost,::1,100.64.0.0/10,192.168.0.0/16,10.0.0.0/8` |
| `JEV_DB_PATH` | SQLite 运行库文件路径 | `data/jev_workbench.sqlite3` |
| `JEV_ARTIFACTS_DIR` | 运行截图帧等产物根目录 | `artifacts` |
| `JEV_MAX_CONCURRENT_RUNS` | 后台并发执行任务数上限 | `1` |

- **非回环无密码启动保护（Fail-Closed）**：
  - 判定回环地址：`bind_host` 属于 `{"127.0.0.1", "::1", "localhost"}` 或可解析为 loopback IP。
  - 当 `JEV_ADMIN_PASSWORD` 未配置（空/纯空白）且绑定**非回环地址**且未开启 `JEV_AUTO_GENERATE_PASSWORD=true` 时，**拒绝启动**并抛出 `StartupAuthError`（CLI 捕获后打印明确配置提示并以非零状态码退出），严禁裸奔暴露内网端口。
  - 当开启 `JEV_AUTO_GENERATE_PASSWORD=true`（或绑定回环地址且未配置密码）时，生成一次性高熵密码（`secrets.token_urlsafe(24)`）并在启动日志中打印一次，绝不通过任何 HTTP 接口回显。

#### 2) HMAC-SHA256 会话 Cookie、CSRF 校验与 IP 登录限流

- **会话令牌（`jev_session` Cookie）**：
  - 格式：`base64url(payload_json).base64url(HMAC-SHA256(secret, payload_b64))`。
  - `payload` 包含：`{"sub": username, "sid": token_hex(16), "csrf": token_urlsafe(24), "iat": int, "exp": int}`。
  - 响应头设置：`Set-Cookie: jev_session=<token>; HttpOnly; SameSite=Lax; Path=/; Max-Age=<ttl>`（启用 HTTPS/Secure 时附加 `; Secure`）。
  - 密码校验与签名/CSRF 校验一律使用 `hmac.compare_digest`。
  - **登出吊销**：`AuthManager` 维护线程安全的已吊销 `sid` 集合（附带过期时间戳自动清理），`POST /api/auth/logout` 立即吊销当前 `sid` 并下发 `Max-Age=0` 清除 Cookie。
- **写接口 CSRF 防护**：
  - 除 `POST /api/auth/login` 外，所有状态变更请求（`POST` / `PUT` / `PATCH` / `DELETE`）必须先通过会话 Cookie 鉴权，并携带请求头 `X-CSRF-Token`，与已验签会话中的 `csrf` 字段做常量时间比对；缺失或不匹配返回 `403 Forbidden`。
- **IP 级登录失败限流退避（`LoginRateLimiter`）**：
  - 默认策略：同一客户端 IP 在滚动窗口（默认 `300s`）内连续失败达到阈值（默认 `5` 次）后进入指数退避锁定（如 `2^(failures - threshold) * base_backoff_sec`，上限 `300s`），触发时返回 `429 Too Many Requests` + `Retry-After` 头与 `{"error": "...", "retry_after_sec": ...}`。
  - 登录成功后立即清空该 IP 的失败计数与锁定状态；时间源支持注入以便单测确定性验证。

#### 3) 受测目标 URL 安全闸门（`validate_target_url`）

- 仅允许 `http://` 与 `https://` 协议；明确拦截 `file://`、`javascript:`、`data:`、`chrome://`、`ftp://` 等非 HTTP(S) 协议以及无 host / 畸形 URL。
- **强制黑名单（优先级高于任何白名单配置，不可绕过）**：
  - 阻断云元数据与链路本地网段：`169.254.0.0/16`（含 `169.254.169.254`、`169.254.170.2`）、`fe80::/10`、`fd00:ec2::254`、`0.0.0.0/8`、`::/128`（含 IPv4-mapped IPv6 如 `::ffff:169.254.169.254`）。
  - 阻断常见云元数据主机名：`metadata.google.internal`、`metadata`、`instance-data`。
  - 支持可选 DNS 解析校验（默认开启，可注入 resolver 供离线单测）：若白名单域名解析结果命中上述黑名单 IP，同样拦截，防止 DNS 指向元数据地址。
- **白名单匹配（`JEV_TARGET_ALLOWLIST`）**：
  - 支持 IP 精确匹配、CIDR 网段匹配（`100.64.0.0/10`、`192.168.0.0/16` 等）、精确域名（大小写不敏感）与通配子域（`*.mirashot.com` 匹配 `app.mirashot.com` / `a.b.mirashot.com`，不匹配 `evil-mirashot.com`）。
  - 命中拦截时抛出 `TargetNotAllowedError(ValueError)`，HTTP 层统一返回 `403 Forbidden`。

---

### 2.2 SQLite 测试运行库（`jev_ultrafast/store.py`）

使用标准库 `sqlite3`，开启 `PRAGMA journal_mode=WAL`、`PRAGMA foreign_keys=ON`、`busy_timeout=5000`，以线程锁保护并发读写，提供清晰的数据访问层 `RunStore`：

#### 1) 数据表结构

- **`runs` 表**：
  - `id TEXT PRIMARY KEY`
  - `title TEXT NOT NULL`
  - `target_url TEXT NOT NULL`
  - `goal TEXT NOT NULL`
  - `profile_id TEXT`（启动加载的登录态 Profile）
  - `save_profile_id TEXT`（执行完成后可选写回的登录态 Profile）
  - `mode TEXT NOT NULL`（`auto` | `step`）
  - `status TEXT NOT NULL`（`queued` | `running` | `paused` | `passed` | `failed` | `blocked` | `cancelled`）
  - `stop_reason TEXT`
  - `error_message TEXT`
  - `config_json TEXT NOT NULL`（非敏感执行配置：`max_steps`、`timeout_sec`、`choice_backend`、`verifiers`、`upload_files` 等）
  - `verdict_json TEXT`（独立终态断言结果 JSON）
  - `telemetry_summary_json TEXT`（Console/JS/Network/WebSocket 遥测计数与摘要 JSON）
  - `created_at TEXT NOT NULL`
  - `started_at TEXT`
  - `finished_at TEXT`
  - `elapsed_ms INTEGER NOT NULL DEFAULT 0`
- **`run_steps` 表**：
  - `id INTEGER PRIMARY KEY AUTOINCREMENT`
  - `run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE`
  - `step_index INTEGER NOT NULL`（`0` 为初始观测，执行步骤从 `1` 递增）
  - `url TEXT`
  - `page_title TEXT`
  - `elements_summary_json TEXT`（当前观测元素摘要列表：`id/role/label/value`）
  - `decision_json TEXT`（决策 `operation`、`target`、`choice`、`confidence`、`probabilities`、`operation_probabilities`、`target_probabilities`、`backend`、`latency_ms`）
  - `action_json TEXT`（执行动作 `action`、`kind`、`text`、`files`、`wait_sec`）
  - `page_changed INTEGER`（`NULL` / `0` / `1`）
  - `frame_name TEXT`（相对文件名如 `step_0001.jpg`，对应 `artifacts/runs/<run_id>/step_0001.jpg`）
  - `latency_ms INTEGER NOT NULL DEFAULT 0`
  - `elapsed_ms INTEGER NOT NULL DEFAULT 0`
  - `created_at TEXT NOT NULL`
  - `UNIQUE(run_id, step_index)`

#### 2) 核心方法

- `create_run(...) -> dict`
- `get_run(run_id) -> dict | None`
- `list_runs(*, limit=50, offset=0, status=None) -> tuple[list[dict], int]`
- `update_run(run_id, **fields) -> dict`
- `append_step(run_id, step_data) -> dict`
- `list_steps(run_id) -> list[dict]`
- `close()`

---

### 2.3 异步任务执行器与状态机（`jev_ultrafast/runner.py`）

实现 `RunManager`，负责任务排队、后台执行、控制信号（`pause` / `resume` / `step` / `cancel`）、截图帧落盘、登录态回写及 SSE 事件广播：

#### 1) 状态流转规则

```text
queued ──(worker pickup)──► running ◄──(resume)──► paused
  │                            │                     │
  └──(cancel)──► cancelled ◄───┴───────(cancel)──────┘
                               │
                               ▼ (loop finished + independent verify)
                       passed | failed | blocked
```

- **`auto` 模式**：
  - 启动后进入 `running`，每轮循环前检查 `cancel` / `pause` 信号（**绝不在浏览器写操作中途中断或盲重试**）：
    1. 若收到 `pause`：状态切为 `paused`，广播 `status` 事件并阻塞等待 `resume` / `step` / `cancel`。
    2. 调用 `agent.command("predict", {})`，广播 `prediction` 事件（含观测元素、操作/目标概率与最新帧 URL）。
    3. 再次检查 `cancel` / `pause`（若在 `predict` 期间收到 `pause`，则保留已预测决策并切入 `paused`，等待人工 `step` 确认或 `resume`）。
    4. 调用 `agent.command("act", {"fingerprint": ...})`（若遇 `StalePage` 则按 Jev 原则清空决策、重新观测，绝不盲重试写操作）。
    5. 落盘截图帧至 `artifacts/runs/<run_id>/step_<NNNN>.jpg`，写入 `run_steps`，广播 `step` 与 `telemetry` 事件。
- **`step`（单步调试 / `Choose next`）模式**：
  - 初始观测落盘（`step_0000.jpg`）后自动执行一次 `predict`，广播 `prediction` 事件，并将状态置为 `paused`（`awaiting_step=True`），等待人工指令：
    - `POST /api/runs/{run_id}/step`（默认 `{"action": "execute"}`）：执行当前已预测的动作（`act`），落盘步骤与新帧，若未结束则继续下一轮 `predict` 并再次停在 `paused`；
    - `POST /api/runs/{run_id}/step` 携带 `{"action": "skip"}`：放弃当前预测决策（不执行浏览器写操作），重新观测页面并重新预测后保持 `paused`；
    - `POST /api/runs/{run_id}/resume`：切换为 `auto` 模式并继续自动运行；
    - `POST /api/runs/{run_id}/cancel`：立即中止任务并清理浏览器。
- **终态独立断言与登录态回写**：
  - 非取消结束时，先抓取 `telemetry_summary = browser.telemetry_snapshot()`（兼容不含遥测的 Mock）。
  - 若任务配置了 `verifiers`：调用 `agent.verify(verifiers)`，严格按独立断言结论映射终态：`PASS -> passed`、`FAIL -> failed`、`BLOCKED -> blocked`（遵循 `DONE != passed` 铁律）。
  - 若未配置 `verifiers`：`agent.state["status"] == "done"` 映射为 `passed`（并在 `verdict_json` 中显式标记 `{"verdict": "PASS", "verified": false}`），`blocked` 映射为 `blocked`。
  - 若配置了 `save_profile_id` 且浏览器已初始化（且任务未在启动前失败）：在 `agent.close()` 前调用 `agent.browser.save_profile(save_profile_id)` 将最新 Cookie 与 localStorage 持久化回受控 Profile 目录，方便人工跑一次登录指令即沉淀测试账号登录态。
  - **可测试性注入**：`RunManager` 接收可选 `agent_factory` 参数，生产默认构造真实 [`Agent`](../../../jev_ultrafast/agent.py)，单测可注入零成本离线假 Agent 完整覆盖所有状态机路径。

#### 2) SSE 事件广播（`RunEventHub`）

- 每个 `run_id` 维护订阅者有界队列（如 `maxsize=128`），发布事件不阻塞执行线程。
- 事件类型：`snapshot`（建连立即下发全量当前状态）、`status`、`prediction`、`step`、`telemetry`、`verdict`、`done`。
- 空闲心跳：周期性发送 SSE 注释行 `: ping\n\n`（可配置间隔，默认 15s），终端状态的任务建连后下发 `snapshot` + `done` 即正常关闭流。

---

### 2.4 Profile 列表与删除扩展（`jev_ultrafast/profiles.py`）

在保留现有 `validate_profile_id`、`save_storage_state`、`load_storage_state` 基础上新增：

- `list_profiles(*, profiles_dir=None) -> list[dict[str, Any]]`：扫描 `profiles_dir` 下合法子目录的 `storage_state.json`，**仅返回脱敏元信息**（`profile_id`、`saved_at`、`cookie_count`、`origin_count`），**绝不返回 Cookie 值或 localStorage 明文内容**。
- `delete_profile(profile_id, *, profiles_dir=None) -> bool`：先经 `validate_profile_id` 与符号链接/路径逃逸校验，安全删除对应 `storage_state.json` 及空目录，存在返回 `True`，不存在返回 `False`。

---

### 2.5 REST API 与 SSE 路由契约（`jev_ultrafast/server.py`）

统一安全响应头：`X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY`、`Referrer-Policy: no-referrer`、`Cache-Control: no-store`（静态帧接口除外，使用 `Cache-Control: private, max-age=3600`）。JSON 请求体上限 `256 KiB`。

| 方法与路径 | 鉴权 / CSRF | 说明与返回 |
| --- | --- | --- |
| `GET /healthz` | 无需鉴权 | 存活探针，返回 `200 {"status": "ok"}` |
| `POST /api/auth/login` | 公开（受 IP 限流） | 校验用户名密码，签发 `jev_session` Cookie，返回 `200 {authenticated, username, csrf_token, expires_at}`；错误 `401`，限流 `429` + `Retry-After` |
| `POST /api/auth/logout` | Cookie + CSRF | 吊销会话并清除 Cookie，返回 `200 {authenticated: false}` |
| `GET /api/auth/me` | Cookie | 返回当前登录态与 `csrf_token`，未登录 `401` |
| `GET /api/profiles` | Cookie | 返回脱敏 Profile 元信息列表 `{profiles: [...]}` |
| `DELETE /api/profiles/{profile_id}` | Cookie + CSRF | 删除指定 Profile，返回 `200 {deleted: true, profile_id}` 或 `404` |
| `POST /api/runs` | Cookie + CSRF | 校验 SSRF 白名单、`goal`、`mode`、`profile_id`、`save_profile_id`、`verifiers`，落库并入队，返回 `201 {run: ...}` |
| `GET /api/runs` | Cookie | 分页/按状态查询运行历史 `{runs: [...], total: N}` |
| `GET /api/runs/{run_id}` | Cookie | 查询单次运行详情及完整 `steps` 列表 `{run: ..., steps: [...]}` |
| `POST /api/runs/{run_id}/pause` | Cookie + CSRF | 暂停运行中任务，返回 `200 {run: ...}`（非法状态 `409`） |
| `POST /api/runs/{run_id}/resume` | Cookie + CSRF | 恢复暂停任务为自动运行，返回 `200 {run: ...}` |
| `POST /api/runs/{run_id}/step` | Cookie + CSRF | 单步确认执行或跳过（`{"action": "execute"|"skip"}`），返回 `200 {run: ...}` |
| `POST /api/runs/{run_id}/cancel` | Cookie + CSRF | 中止排队/运行/暂停中任务，返回 `200 {run: ...}` |
| `GET /api/runs/{run_id}/stream` | Cookie | `text/event-stream; charset=utf-8` 实时推流（`snapshot`/`status`/`prediction`/`step`/`telemetry`/`verdict`/`done`） |
| `GET /api/runs/{run_id}/frames/{frame_name}` | Cookie | 受鉴权读取 `artifacts/runs/<run_id>/<frame_name>` JPEG 帧（强校验文件名防目录穿越） |

---

## 三、分步实施计划

### Step 1：扩展 Profile 列表/删除与实现鉴权/SSRF 模块
- **改动文件**：
  - [`jev_ultrafast/profiles.py`](../../../jev_ultrafast/profiles.py)：新增 `list_profiles()`、`delete_profile()`（仅返回脱敏元信息，严格防路径穿越与软链逃逸）。
  - 新增 `jev_ultrafast/auth.py`：实现 `AuthConfig`、`StartupAuthError`、`TargetNotAllowedError`、`SessionInfo`、`LoginRateLimiter`、`AuthManager`（HMAC-SHA256 Cookie 签发/验签/登出吊销、CSRF 校验、非回环无密码启动保护）以及 `TargetAllowlist` / `validate_target_url()`（协议校验、云元数据强制黑名单、可选 DNS 解析核查、域名/通配/CIDR 白名单匹配）。
- **验证命令**：`uv run ruff check jev_ultrafast/profiles.py jev_ultrafast/auth.py`

### Step 2：实现 SQLite 运行库与异步执行状态机
- **改动文件**：
  - 新增 `jev_ultrafast/store.py`：实现 `RunStore`（WAL 模式、`runs` 与 `run_steps` schema 自动初始化、线程安全 CRUD 与分页查询）。
  - 新增 `jev_ultrafast/runner.py`：实现 `RunEventHub`（有界队列 SSE 发布订阅）与 `RunManager`（FIFO 队列调度、`auto` / `step` 执行循环、`pause` / `resume` / `step` / `cancel` 控制原语、`StalePage` 安全重观测、截图帧落盘、独立终态断言接入、`save_profile_id` 写回与可注入 `agent_factory`）。
- **验证命令**：`uv run ruff check jev_ultrafast/store.py jev_ultrafast/runner.py`

### Step 3：实现内网 HTTP/SSE Web 服务与导出入口
- **改动文件**：
  - 新增 `jev_ultrafast/server.py`：实现 `IntranetServer` / `create_server()`（基于 `ThreadingHTTPServer`，路由分发、鉴权与 CSRF 中间件、REST API、SSE 流处理器、受鉴权帧文件服务、优雅关闭与 `main()` CLI 入口）。
  - [`jev_ultrafast/__init__.py`](../../../jev_ultrafast/__init__.py)：导出新增公共符号（`AuthConfig`、`AuthManager`、`RunStore`、`RunManager`、`create_server`、`validate_target_url`、`list_profiles`、`delete_profile` 等）。
  - [`pyproject.toml`](../../../pyproject.toml)：新增 `jev-server = "jev_ultrafast.server:main"` 脚本入口（保留原有 `jev = "jev_ultrafast.demo:main"` 不变）。
  - [`.env.example`](../../../.env.example)：补充 `JEV_BIND_HOST`、`JEV_PORT`、`JEV_ADMIN_USERNAME`、`JEV_ADMIN_PASSWORD`、`JEV_SESSION_SECRET`、`JEV_TARGET_ALLOWLIST`、`JEV_DB_PATH` 等示例配置注释（均留空值，不写入真实凭据）。
- **验证命令**：`uv run ruff check .`

### Step 4：编写全面离线单元测试与全量门禁验证
- **改动文件**：
  - 新增 `tests/test_intranet_server.py`：使用本地 ephemeral 端口启动真实 `IntranetServer` + 离线 `FakeAgent`（零付费 API 调用），系统覆盖：
    1. 未登录访问受保护 API / SSE / 截图帧一律返回 `401`；`/healthz` 返回 `200`。
    2. 登录签发 `HttpOnly; SameSite=Lax` Cookie、`/api/auth/me` 返回用户信息与 `csrf_token`、缺失或错误 `X-CSRF-Token` 写请求返回 `403`、`/api/auth/logout` 吊销旧 Cookie 后再次访问返回 `401`。
    3. IP 级连续登录失败限流退避返回 `429` 与 `Retry-After`，登录成功后清零计数。
    4. 非回环绑定（`0.0.0.0`）未配置密码时默认拒绝启动（`StartupAuthError`）；开启 `auto_generate_password` 时生成高熵一次性密码且可正常登录。
    5. SSRF 闸门：放行白名单内网/域名（`127.0.0.1`、`100.64.x.x`、`192.168.x.x`、`*.mirashot.com`），严格拦截 `file://`、`javascript:`、`http://169.254.169.254/latest/meta-data/`、IPv4-mapped IPv6 元数据地址、解析到元数据 IP 的域名以及非白名单外网域名。
    6. Profile 管理：`GET /api/profiles` 仅返回脱敏计数与时间（不泄露 Cookie/token 值），`DELETE /api/profiles/{id}` 正常删除并拦截路径穿越。
    7. 任务全生命周期与 SQLite 落库回放：
       - `auto` 模式运行完成 + 独立 `verifiers` 判定 `passed` / `failed` + 截图帧受鉴权下载 + `save_profile_id` 写回验证；
       - `step` 模式预测后停在 `paused` -> `step(execute)` / `step(skip)` -> `resume` 完成；
       - 运行中 `pause` -> `resume` 与 `cancel` 中止流转；
       - `GET /api/runs/{id}/stream` 实时接收 `snapshot`、`prediction`、`step`、`status`、`done` 事件；
       - 重建 `RunStore` 实例验证 SQLite 持久化历史与步骤回放完整一致。
- **全量验证命令**：
  - `uv run ruff check .`
  - `uv run pytest -q`
  - `node --check jev_ultrafast/static/app.js`
  - `uv build`
  - `git diff --check`

---

## 四、验收标准

1. `jev_ultrafast/auth.py`、`store.py`、`runner.py`、`server.py` 与 `profiles.py` 扩展全部按契约落地，保持 Jev 观测索引驱动、不盲重试写操作、独立终态验证与凭据隔离原则。
2. `tests/test_intranet_server.py` 完整覆盖鉴权、CSRF、限流、非回环启动保护、SSRF 拦截、任务状态机、SSE 推流、截图帧鉴权与 SQLite 持久化，且完全离线运行。
3. 门禁命令 `uv run ruff check . && uv run pytest -q && node --check jev_ultrafast/static/app.js && uv build && git diff --check` 全部通过。
4. PR 提向 `ZenWayne/jev-ultrafast` 的 `main` 分支，不修改任何其他业务仓库。

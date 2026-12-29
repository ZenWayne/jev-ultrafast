# JEV-4 需求规格（FRD）与实施计划：受测环境管理、机密变量脱敏注入与 `video_maker` 端到端冒烟套件库

- **Issue**: `JEV-4` (`feat(suites,playbooks): 新增受测环境管理与 video_maker 端到端视频制作流程冒烟测试套件库`)
- **日期**: 2026-12-29
- **目标仓库**: `ZenWayne/jev-ultrafast`（base: `main`，严禁向上游 `browser-use/jev-ultrafast` 发起 PR，严禁修改 `/home/wayne/tools/video_maker` 或其他业务仓库）
- **上游依赖**:
  - `JEV-1`：`ManagedChromium`、`CDPClient`、`TelemetryCollector`、`profiles.py` 存储态管理、`fixtures.py`
  - `JEV-2`：双模决策引擎（`model.py`）、长异步等待与超时预算（`agent.py`）、独立终态断言（`verifiers.py`）
  - `JEV-3`：内网认证与 SSRF 闸门（`auth.py`）、SQLite 运行库（`store.py`）、后台运行调度与 SSE 事件流（`runner.py`、`server.py`）
- **`needs_design`**: `false`
  - **理由**：本单仅交付纯后端模块（`jev_ultrafast/environments.py`、`jev_ultrafast/playbooks.py`）、SQLite 表结构扩展、运行期机密脱敏链路（`runner.py`/`server.py`）、CRUD 与套件编排 REST API 及单元测试（`tests/test_playbooks_and_secrets.py`），不涉及任何前端页面、UI 组件交互或视觉布局改造（Web 指挥台前端页面归属 `JEV-5`）。Gate 1 审批通过后可直接进入 `04-Dev`。

---

## 一、背景与目标

在 `JEV-1` ~ `JEV-3` 已经具备受管无头 Chromium、持久化登录态 Profile、长异步等待、独立终态断言及内网鉴权 Web 服务底座的基础上，本单面向日常回归与 `video_maker`（MiraShot）视频制作全链路冒烟测试，沉淀两层可复用资产：

1. **受测环境与机密变量管理（Environments & Secrets）**：将不同环境（本地 K3s、CN、Global、自定义 Web 项目）的基础地址、默认登录态 Profile、非敏感测试参数与测试账号机密凭证统一持久化在服务端 SQLite 中；机密变量静态加密存储、前端永不回传明文、执行期仅在服务端内存中安全注入并在全部落库/API/SSE 日志中强制掩码脱敏。
2. **参数化指令模板与串行端到端冒烟套件（Playbooks & Suites）**：严格遵循 Jev「纯自然语言目标 + 独立只读终态断言」原则（**绝不编写脆弱的 CSS/XPath 选择器脚本或站点硬编码操作序列**），内置 `video_maker` 登录 → 建项目对话 → 分镜生图 → 分镜生视频与时间轴预览 4 段端到端冒烟模板与空白自由模板，支持在线编辑/克隆，以及共享 `profile_id` 的多用例串行套件编排、前置失败短路与套件级证据链汇总报告。

### 非目标（Non-Goals）

- 不实现前端 Web 指挥台页面、环境/模板编辑表单或套件报告 UI（归属 `JEV-5`）。
- 不修改 `/home/wayne/tools/video_maker` 或任何外部业务仓库代码。
- 不破坏现有 [`jev_ultrafast/demo.py`](../../../jev_ultrafast/demo.py) 与既有 `/api/runs`、`/api/profiles`、`/api/auth/*` 接口的向后兼容性。
- 不引入需要原生编译的重型第三方加密/Web 依赖，继续保持标准库优先（`sqlite3`、`hmac`、`hashlib`、`secrets`、`http.server`）。
- 单元测试严禁调用真实付费模型 API 或发起外网请求。

---

## 二、功能需求与接口契约（FRD）

### 2.1 受测环境与服务端机密变量管理（`jev_ultrafast/environments.py`）

#### 1) SQLite 表结构（复用 `RunStore` 连接与线程锁）

在 `RunStore` 托管的同一 SQLite 数据库（`JEV_DB_PATH`）中新增表 `environments`：

```sql
CREATE TABLE IF NOT EXISTS environments (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    base_url TEXT NOT NULL,
    default_profile_id TEXT,
    variables_json TEXT NOT NULL DEFAULT '{}',
    secrets_json TEXT NOT NULL DEFAULT '{}',
    is_builtin INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
```

- **标识校验**：`id` 必须匹配 `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`（禁止路径分隔符与 `..`）。
- **`base_url` 校验**：
  - 保存/更新环境时执行语法与 SSRF 硬黑名单校验：仅允许 `http://` / `https://`、禁止控制字符/反斜杠/内嵌 `user:pass@`、阻断云元数据硬黑名单（`169.254.0.0/16`、`fe80::/10`、`fd00:ec2::254/128`、`metadata.google.internal` 等）。
  - 保存时不强制拦截不在当前 `JEV_TARGET_ALLOWLIST` 的域名（以免阻塞预置 `mirashot-cn` / `mirashot-global` 入库）；**真正发起执行时**，拼装后的完整 `target_url` 必须经过 [`TargetAllowlist.validate`](../../../jev_ultrafast/auth.py) 强制校验，未放行目标一律返回 `403 Forbidden`。
- **`default_profile_id` 校验**：非空时必须通过 [`validate_profile_id`](../../../jev_ultrafast/profiles.py)。
- **`variables` 校验**：键值均为字符串，键名匹配 `^[A-Za-z_][A-Za-z0-9_]{0,63}$`，单环境最多 64 个变量，单值长度上限 2000 字符。

#### 2) 服务端机密变量静态加密（零新增第三方依赖）

- **主密钥解析（`SecretBox`）**：
  1. 优先读取环境变量 `JEV_SECRETS_KEY`（非空字符串），通过域隔离 `HMAC-SHA256(raw, b"jev-secrets-master-v1")` 派生 32 字节主密钥。
  2. 若未设置 `JEV_SECRETS_KEY` 且 `db_path != ":memory:"`：自动在 `<db_dir>/.jev_secrets.key` 原子创建（`os.O_CREAT | os.O_EXCL`, `0o600`）或加载 32 字节随机主密钥，确保服务端重启后已加密的机密变量仍可正常解密（同时在 `.env.example` 中补充 `JEV_SECRETS_KEY` 配置项说明）。
  3. 若未设置 `JEV_SECRETS_KEY` 且 `db_path == ":memory:"`：使用进程内临时随机 32 字节主密钥。
- **认证加密算法（Encrypt-then-MAC，版本化信封 `enc:v1:<b64url>`）**：
  - 每次加密生成 16 字节随机 `nonce = secrets.token_bytes(16)`。
  - 派生独立子密钥：`enc_key = HMAC-SHA256(master_key, b"enc:v1:" + nonce)`、`mac_key = HMAC-SHA256(master_key, b"mac:v1:" + nonce)`。
  - 使用计数器模式 PRF 流密钥（`HMAC-SHA256(enc_key, counter.to_bytes(4, "big"))`）与明文异或得到 `ciphertext`。
  - 计算认证标签：`tag = HMAC-SHA256(mac_key, b"v1|" + aad + b"|" + nonce + ciphertext)`，其中 `aad = f"{env_id}:{secret_key}".encode("utf-8")`，防止密文在不同环境或键名间被替换移植。
  - 解密时先用 `hmac.compare_digest` 校验 `tag`，篡改或密钥不匹配抛出 `SecretDecryptionError`。
- **数据库存储格式（`secrets_json`）**：
  ```json
  {
    "TEST_ACCOUNT_EMAIL": {"ciphertext": "enc:v1:...", "updated_at": "2026-12-29T06:30:00+00:00"},
    "TEST_ACCOUNT_PASSWORD": {"ciphertext": "enc:v1:...", "updated_at": "2026-12-29T06:30:00+00:00"}
  }
  ```

#### 3) 前端/API 机密脱敏与更新语义

- **只读脱敏**：所有面向外部的序列化输出（`GET /api/environments`、`GET /api/environments/{id}`、`POST`/`PUT` 响应）绝不包含 `ciphertext` 或明文值，仅返回：
  ```json
  "secrets": {
    "TEST_ACCOUNT_EMAIL": {"has_value": true, "updated_at": "2026-12-29T06:30:00+00:00"},
    "TEST_ACCOUNT_PASSWORD": {"has_value": true, "updated_at": "2026-12-29T06:30:00+00:00"}
  }
  ```
- **`PUT /api/environments/{id}` 机密补丁语义**：
  - 由于前端永远拿不到机密明文，更新环境时 `secrets` 字段采用**补丁合并语义**：
    - 省略 `secrets` 字段：保留全部现有机密不变；
    - `secrets[k] = "非空字符串"`：加密写入或轮换该机密；
    - `secrets[k] = null`：删除该机密；
    - 未在 `secrets` 字典中出现的已有键：保持原值不变；
    - `secrets[k] = ""`（空串或非字符串/非 `null`）：返回 `400 Bad Request`，防止前端误清空。
- **内置预置环境（幂等 Seed）**：
  - 首次初始化按 `id` 幂等写入 4 个内置环境（`is_builtin = 1`）：
    1. `video-maker-local-k3s`：`base_url = "http://127.0.0.1:30080"`、`default_profile_id = "video-maker-local-k3s"`、`variables = {"PROJECT_PREFIX": "e2e-k3s"}`
    2. `mirashot-cn`：`base_url = "https://cn.mirashot.com"`、`default_profile_id = "mirashot-cn"`、`variables = {"PROJECT_PREFIX": "e2e-cn"}`
    3. `mirashot-global`：`base_url = "https://app.mirashot.com"`、`default_profile_id = "mirashot-global"`、`variables = {"PROJECT_PREFIX": "e2e-global"}`
    4. `custom-web`：`base_url = "http://127.0.0.1:8000"`、`default_profile_id = null`、`variables = {}`
  - 内置环境允许 `PUT` 在线编辑（如修改 K3s NodePort 端口、配置测试账号机密），禁止 `DELETE`（返回 `409 Conflict`）；用户自定义环境允许自由增删改。

---

### 2.2 模板渲染与全链路机密掩码（`SecretRedactor`）

#### 1) 严格单遍模板变量渲染（`render_template`）

- 占位符语法：`{{VAR_NAME}}`（允许花括号内首尾空白，变量名匹配 `[A-Za-z_][A-Za-z0-9_]*`）。
- 单遍正则回调替换（Non-recursive），变量值中包含 `{{...}}` 时绝不二次展开，杜绝模板注入。
- 变量优先级（从高到低）：
  1. 单次执行请求显式传入的 `variables` 覆盖项；
  2. 受测环境的 `variables`（非敏感）与 `secrets`（仅用于 `goal` 的运行期明文渲染）；
  3. 引擎内置上下文变量：`BASE_URL`、`ENV_ID`、`ENV_NAME`、`RUN_TIMESTAMP`（UTC 紧凑时间戳如 `20261229-143000`，同一套件内共享，便于跨步骤引用同一新建项目名）、`SUITE_RUN_ID`（套件执行时提供）；
  4. Playbook 自身声明的 `default_variables`。
- **缺失变量 Fail-Fast**：若模板中存在无法解析的占位符，抛出 `TemplateRenderError(ValueError)` 并附带 `missing_variables` 列表，HTTP 层直接返回 `400 Bad Request`（不启动浏览器）。
- **URL / Verifiers 安全隔离**：`url_path` 与 `verifiers` 仅允许使用非敏感 `variables` 渲染；若引用了 `secrets` 中的键名，直接抛出 `TemplateRenderError` 拒绝执行，防止机密泄露到 URL 查询串或断言报告中。

#### 2) 双份 Goal 与全链路执行日志脱敏

- 对 `goal_template` 执行双份渲染 `render_goal_for_execution(...) -> RenderedGoal(runtime_goal, display_goal, secret_values)`：
  - `display_goal`：所有机密占位符替换为恒定掩码 `******`，**持久化到 SQLite `runs.goal` 并返回给所有 HTTP/SSE 客户端**；
  - `runtime_goal`：仅保存在 `RunManager` 进程内存中并在构造 `Agent` 时传入，运行结束立即从内存字典移除，**绝不写入 SQLite 或任何日志/事件**。
- **`SecretRedactor`**：
  - 接收本次运行的非空 `secret_values`（按长度降序排列避免子串竞争），提供 `redact_text(str)` 与递归 `redact_obj(Any)`，将明文及其 URL 编码形式统一替换为 `******`。
  - 额外密码字段启发式兜底：当 `action["kind"] == "fill"` 且目标元素标签包含 `password` / `passwd` / `密码` / `口令` / `secret`（大小写不敏感）时，强制将 `action["text"]` 掩码为 `******`。
  - 在 [`RunManager._execute_run`](../../../jev_ultrafast/runner.py) 中，所有写入 `store.append_step(...)`（`url`、`page_title`、`elements_summary`、`decision`、`action`）、`store.update_run(...)`（`error_message`、`verdict`、`telemetry_summary`）、`ctrl.latest_*` 与 `events.publish(...)` 的数据在落库和广播前统一经过 `redactor.redact_obj(...)` 脱敏。

---

### 2.3 指令模板库与串行冒烟套件编排（`jev_ultrafast/playbooks.py`）

#### 1) SQLite 表结构

在同一 SQLite 数据库中新增 `playbooks` 与 `suite_runs` 两张表：

```sql
CREATE TABLE IF NOT EXISTS playbooks (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT 'custom',
    url_path TEXT NOT NULL DEFAULT '/',
    goal_template TEXT NOT NULL,
    verifiers_json TEXT NOT NULL DEFAULT '[]',
    default_variables_json TEXT NOT NULL DEFAULT '{}',
    max_steps INTEGER,
    timeout_sec REAL,
    save_profile INTEGER NOT NULL DEFAULT 0,
    is_builtin INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS suite_runs (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    environment_id TEXT,
    profile_id TEXT,
    status TEXT NOT NULL,
    stop_on_failure INTEGER NOT NULL DEFAULT 1,
    playbook_ids_json TEXT NOT NULL DEFAULT '[]',
    variables_json TEXT NOT NULL DEFAULT '{}',
    items_json TEXT NOT NULL DEFAULT '[]',
    summary_json TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    elapsed_ms INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_suite_runs_created_at ON suite_runs(created_at DESC);
```

- 保存/更新 Playbook 时必须校验：`id` 合法性、`goal_template` 非空且 `<= 4000` 字符、`verifiers` 通过 [`validate_verifier_rules`](../../../jev_ultrafast/verifiers.py)、`max_steps >= 1`（若提供）、`timeout_sec > 0`（若提供）。

#### 2) 内置 5 个开箱即用 Playbook（幂等 Seed，可在线编辑与克隆）

所有内置模板均仅使用**纯自然语言目标 + 独立只读终态断言**，绝不包含任何 CSS/XPath 选择器：

| ID | 名称 | 入口 `url_path` | 关键配置 | 独立终态断言（`verifiers`） |
| --- | --- | --- | --- | --- |
| `vm-01-auth-and-studio` | MiraShot 登录与工作台就绪 | `/` | `save_profile=true`, `max_steps=25`, `timeout_sec=120` | `url_contains("/studio")`, `no_http_5xx`, `no_uncaught_js_errors` |
| `vm-02-create-project-and-chat` | 新建视频项目与 AI 助手流式对话 | `/studio` | `max_steps=30`, `timeout_sec=180`, `default_variables={"PROJECT_PREFIX": "e2e-smoke", "STORY_PROMPT": "..."}` | `url_contains("/studio")`, `no_http_5xx`, `no_uncaught_js_errors` |
| `vm-03-shot-image-generation-e2e` | 分镜首帧/素材生图与 A2UI 确认端到端 | `/studio` | `max_steps=35`, `timeout_sec=360`, `default_variables={"PROJECT_PREFIX": "e2e-smoke"}` | `images_decoded(min_ready=1)`, `no_http_5xx`, `no_uncaught_js_errors` |
| `vm-04-shot-video-and-timeline-preview-e2e` | 分镜视频生成与时间轴预览导出端到端 | `/studio` | `max_steps=40`, `timeout_sec=600`, `default_variables={"PROJECT_PREFIX": "e2e-smoke"}` | `video_playable(min_ready=1, min_duration=0.1)`, `no_http_5xx`, `no_uncaught_js_errors` |
| `custom-freeform` | 自定义自由自然语言测试指令 | `{{TARGET_URL}}` | `max_steps=25`, `timeout_sec=120` | `no_http_5xx`, `no_uncaught_js_errors` |

- `vm-01-auth-and-studio` 的 `goal_template` 引用 `{{TEST_ACCOUNT_EMAIL}}` 与 `{{TEST_ACCOUNT_PASSWORD}}`，登录成功后自动写回共享 `profile_id` 持久化登录态。
- `vm-02` / `vm-03` / `vm-04` 均使用 `{{PROJECT_PREFIX}}-{{RUN_TIMESTAMP}}` 作为同一套件内新建并续接的项目名称，天然串联上下文。
- 内置 Playbook 允许 `PUT` 在线微调，也提供 `POST /api/playbooks/{id}/clone` 一键克隆为可自由增删的自定义模板；禁止直接 `DELETE` 内置模板（返回 `409 Conflict`）。

#### 3) 串行端到端套件编排（`SuiteRunner`）

- **启动前全量预检（Fail-Fast）**：
  1. 校验 `playbook_ids` 非空列表（上限 20 个）且每个 ID 存在；
  2. 若指定 `environment_id`，校验环境存在并加载非敏感变量与解密后的机密字典；
  3. 确定共享登录态：`shared_profile_id = request.profile_id or (env.default_profile_id if env else None)`，校验合法性；
  4. 为整套运行固定同一 `RUN_TIMESTAMP` 与 `SUITE_RUN_ID`，一次性渲染所有步骤的 `target_url`、`verifiers`、双份 `goal`（若任一步骤缺变量或 URL 引用机密，直接返回 `400`）；
  5. 对所有步骤渲染后的 `target_url` 逐一执行 [`TargetAllowlist.validate`](../../../jev_ultrafast/auth.py)（任一命中 SSRF/白名单拦截直接返回 `403`）。
- **串行调度与共享登录态**：
  - 在 SQLite `suite_runs` 创建初始记录（`status="queued"`，每个 item 初始 `status="pending"`）后立即返回 `201 Created`，由后台线程按序执行。
  - 每个步骤调用 `RunManager.submit_run(...)`，统一传入 `profile_id=shared_profile_id`；若该 Playbook 声明 `save_profile=True` 且存在 `shared_profile_id`，同时传入 `save_profile_id=shared_profile_id`，确保 `vm-01` 登录态持久化并自动传递给 `vm-02` ~ `vm-04`。
  - 通过订阅 `runner.events.subscribe(child_run_id)` + 检查终态事件等待子任务完成（零忙轮询），收集子任务的 `run_id`、`status`、`stop_reason`、`verdict`、`telemetry_summary`、`elapsed_ms`、`step_count`、`last_frame_url` 写入对应 item 证据链。
- **前置失败短路策略（`stop_on_failure`，默认 `true`）**：
  - 若某步骤最终状态不为 `passed`（如 `failed` / `blocked` / `cancelled`）且 `stop_on_failure=True`，立即将后续所有 `pending` 步骤标记为 `status="skipped"`、`skip_reason="short_circuited_after:<playbook_id>:<status>"` 并结束套件执行。
  - 若 `stop_on_failure=False`，继续执行后续步骤，最终在汇总报告中记录每步结果。
- **套件取消与汇总报告**：
  - 支持 `POST /api/suites/{id}/cancel`：若当前有正在运行的子 `run_id`，联动调用 `runner.cancel_run(active_run_id)`，并将剩余步骤标记 `skipped`。
  - 终态 `summary` 包含：`total`、`passed`、`failed`、`blocked`、`cancelled`、`skipped`、`short_circuited`、`elapsed_ms`，套件终态 `status` 按 `cancelled > failed > blocked > passed` 归约。

---

### 2.4 REST API 契约（`jev_ultrafast/server.py`）

所有接口均沿用 `JEV-3` 鉴权契约：`GET` 要求有效 `jev_session` Cookie；`POST` / `PUT` / `DELETE` 同时要求 `X-CSRF-Token` 校验（缺失/无效返回 `401` / `403`）。

| 方法与路径 | 说明 | 成功状态码 |
| --- | --- | --- |
| `GET /api/environments` | 列出所有受测环境（机密仅返回 `has_value: true`） | `200` |
| `POST /api/environments` | 新建自定义受测环境（加密保存 `secrets`） | `201` |
| `GET /api/environments/{id}` | 获取单个受测环境详情（脱敏） | `200` |
| `PUT /api/environments/{id}` | 更新受测环境（`secrets` 按补丁语义合并/删除） | `200` |
| `DELETE /api/environments/{id}` | 删除自定义受测环境（内置返回 `409`） | `200` |
| `GET /api/playbooks` | 列出所有指令模板（支持 `?category=` 过滤） | `200` |
| `POST /api/playbooks` | 新建自定义指令模板 | `201` |
| `GET /api/playbooks/{id}` | 获取单个指令模板详情 | `200` |
| `PUT /api/playbooks/{id}` | 在线更新指令模板 | `200` |
| `DELETE /api/playbooks/{id}` | 删除自定义指令模板（内置返回 `409`） | `200` |
| `POST /api/playbooks/{id}/clone` | 克隆指定模板为新的可编辑自定义模板 | `201` |
| `POST /api/suites/run` | 预检并异步启动串行冒烟套件，返回 `suite_run` | `201` |
| `GET /api/suites` | 分页查询套件运行历史（`limit`/`offset`/`status`） | `200` |
| `GET /api/suites/{id}` | 查询套件汇总报告与每步证据链（脱敏） | `200` |
| `POST /api/suites/{id}/cancel` | 取消排队中或执行中的套件及其活跃子任务 | `200` |
| `POST /api/runs`（向后兼容扩展） | 可选接受 `environment_id` / `playbook_id` / `variables` 直接按模板发起单次运行；未传时行为与 `JEV-3` 完全一致 | `201` |

---

## 三、分步实施计划

### Step 1：受测环境、加密存储与脱敏渲染模块（`jev_ultrafast/environments.py`）

- **改动文件**：
  - 新增 [`jev_ultrafast/environments.py`](../../../jev_ultrafast/environments.py)
  - 更新 [`jev_ultrafast/store.py`](../../../jev_ultrafast/store.py)（暴露线程安全的连接/锁协作访问器，或提供 `execute_in_lock` 供 `EnvironmentStore`/`PlaybookStore` 共享同一 SQLite 实例，确保 `:memory:` 与文件库一致）
  - 更新 [`.env.example`](../../../.env.example)（补充 `JEV_SECRETS_KEY=` 配置说明）
- **核心接口**：
  - `SecretBox`（`encrypt(plaintext, aad)` / `decrypt(ciphertext, aad)` / `resolve_master_key(...)`）
  - `SecretRedactor`（`redact_text` / `redact_obj` / `is_sensitive_field_label`）
  - `TemplateRenderError`、`render_template`、`render_goal_for_execution`、`resolve_target_url`
  - `EnvironmentStore`（`init_schema`、`seed_builtins`、`list_environments`、`get_environment`、`create_environment`、`update_environment`、`delete_environment`、`resolve_runtime_secrets`）
- **验证命令**：`uv run ruff check jev_ultrafast/environments.py jev_ultrafast/store.py`

### Step 2：运行引擎全链路脱敏与内存态 `runtime_goal` 隔离（`jev_ultrafast/runner.py`）

- **改动文件**：
  - 更新 [`jev_ultrafast/runner.py`](../../../jev_ultrafast/runner.py)
- **关键改动**：
  - `RunManager.submit_run` 增加可选参数 `runtime_goal: str | None = None`、`secret_values: Sequence[str] | None = None`、`metadata: dict[str, Any] | None = None`（`environment_id`、`playbook_id`、`suite_run_id` 等非敏感元信息写入 `config`）。
  - 在 `RunManager` 内部新增受锁保护的 `_runtime_contexts: dict[str, _RuntimeSecretContext]`（仅保存 `runtime_goal` 与 `SecretRedactor`，绝不写入 SQLite），`_default_agent_factory` 优先使用 `runtime_goal`，`_execute_run` 的 `finally` 块中立即清理。
  - 在 `_execute_run` 落库 `append_step` / `update_run` 及发布 SSE 事件（`step`/`prediction`/`telemetry`/`verdict`/`status`/`done`）前，统一通过 `redactor.redact_obj(...)` 及密码输入框标签兜底掩码处理。
- **验证命令**：`uv run pytest -q tests/test_intranet_server.py`（确保 JEV-3 既有行为零回归）

### Step 3：Playbook 模板库、内置 `video_maker` 套件与串行编排器（`jev_ultrafast/playbooks.py`）

- **改动文件**：
  - 新增 [`jev_ultrafast/playbooks.py`](../../../jev_ultrafast/playbooks.py)
- **核心接口**：
  - `BUILTIN_PLAYBOOKS`（`vm-01-auth-and-studio`、`vm-02-create-project-and-chat`、`vm-03-shot-image-generation-e2e`、`vm-04-shot-video-and-timeline-preview-e2e`、`custom-freeform`）
  - `PlaybookStore`（`init_schema`、`seed_builtins`、`list_playbooks`、`get_playbook`、`create_playbook`、`update_playbook`、`delete_playbook`、`clone_playbook`、`create_suite_run`、`get_suite_run`、`list_suite_runs`、`update_suite_run`）
  - `SuiteRunner`（`submit_suite`、`get_suite_run`、`list_suite_runs`、`cancel_suite`、`shutdown`，含 fail-fast 预检、共享 `profile_id` 传递、事件订阅等待、前置失败短路与汇总报告生成）
- **验证命令**：`uv run ruff check jev_ultrafast/playbooks.py`

### Step 4：HTTP REST API 接入（`jev_ultrafast/server.py`、`jev_ultrafast/__init__.py`）

- **改动文件**：
  - 更新 [`jev_ultrafast/server.py`](../../../jev_ultrafast/server.py)
  - 更新 [`jev_ultrafast/__init__.py`](../../../jev_ultrafast/__init__.py)（按需导出 `EnvironmentStore`、`PlaybookStore`、`SuiteRunner`）
- **关键改动**：
  - `create_server` 与 `IntranetHTTPServer` 装配 `EnvironmentStore`、`PlaybookStore`、`SuiteRunner`（含 `secrets_key` 可选注入参数便于测试），并在 `close_all()` 中先 `suite_runner.shutdown()` 再关闭 `runner` 与 `store`。
  - `IntranetRequestHandler` 新增 `do_PUT` 与 `/api/environments*`、`/api/playbooks*`、`/api/suites*` 全部路由及完整 Auth/CSRF/SSRF/400/403/404/409 错误处理；扩展 `POST /api/runs` 可选支持 `environment_id`/`playbook_id`/`variables`。
- **验证命令**：`uv run pytest -q tests/test_intranet_server.py`

### Step 5：全面单元测试与全量门禁验证（`tests/test_playbooks_and_secrets.py`）

- **改动文件**：
  - 新增 [`tests/test_playbooks_and_secrets.py`](../../../tests/test_playbooks_and_secrets.py)
- **测试覆盖矩阵（全部离线 Mock，零付费 API 调用）**：
  1. **机密加密与前端脱敏**：验证 SQLite `secrets_json` 中不存在明文、密文带 AAD 绑定防篡改、所有 `GET/POST/PUT /api/environments` 响应仅返回 `has_value: true`、`PUT` 机密补丁合并与 `null` 删除语义正确、密钥文件持久化后跨实例重启可正常解密。
  2. **执行期注入与日志密码掩码**：使用假 `Agent` 模拟读取 `runtime_goal` 并在 `TYPE_TEXT` 步骤返回真实密码作为 `history["text"]` 与元素 `value`，验证：
     - `Agent` 确实收到了渲染后的明文密码（用于真实登录输入）；
     - SQLite `runs.goal`、`run_steps.action_json`、`run_steps.elements_summary_json`、`GET /api/runs/{id}`、`GET /api/suites/{id}`、SSE 事件流中**绝不出现明文密码**（统一掩码为 `******`）。
  3. **模板变量渲染与安全边界**：验证优先级覆盖（request > env > built-in > playbook default）、非递归防注入、缺失变量 `400` 拦截、URL/verifier 引用机密 `400` 拦截、目标 URL 不在 `JEV_TARGET_ALLOWLIST` 时 `POST /api/suites/run` 返回 `403`。
  4. **内置 `video_maker` 模板与克隆编辑**：验证 4 个 `vm-01`~`vm-04` + `custom-freeform` 开箱即用、每个模板均含合法独立断言且无 CSS 选择器、在线 `PUT` 编辑与 `POST /clone` 成功、`DELETE` 内置返回 `409`。
  5. **套件串行执行、共享 Profile 与失败短路**：验证多步骤按序执行且共享同一 `profile_id`（`vm-01` 携带 `save_profile_id`、`vm-02` 继承 `profile_id`）、步骤 2 失败时 `stop_on_failure=True` 自动将步骤 3/4 标记 `skipped` 并输出正确套件汇总报告；验证 `stop_on_failure=False` 继续执行；验证套件运行中 `cancel` 正确中止。
- **全量质量门禁**：
  ```bash
  uv run ruff check .
  uv run pytest -q
  node --check jev_ultrafast/static/app.js
  node --check jev_ultrafast/snapshot.js
  uv build
  git diff --check
  ```

---

## 四、Gate 1 验收检查清单

- [ ] FRD 范围与 Non-Goals 清晰，明确保持纯自然语言目标 + 独立终态断言原则，不引入脆弱选择器脚本。
- [ ] 机密变量静态加密（Encrypt-then-MAC）、API 仅返回 `has_value: true`、`PUT` 补丁语义及运行期全链路掩码脱敏方案无遗漏。
- [ ] `needs_design: false` 判定明确，Gate 1 通过后可直接进入 `04-Dev`。

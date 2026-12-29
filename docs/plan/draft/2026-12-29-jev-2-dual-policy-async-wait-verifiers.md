# JEV-2 需求规格（FRD）与实施计划：双模决策引擎、长异步等待与独立 E2E 终态断言器

- **Issue**: `JEV-2` (`feat(agent,verifiers): 支持双模决策引擎（TypeSafe + OpenAI 兼容兜底）、长异步等待与独立 E2E 终态断言器`)
- **日期**: 2026-12-29
- **目标仓库**: `ZenWayne/jev-ultrafast`（base: `main`，严禁向上游 `browser-use/jev-ultrafast` 发起 PR，严禁修改 `/home/wayne/tools/video_maker` 或其他业务仓库）
- **上游依赖**: `JEV-1`（已合入 `main`，commit `aa91c63`：提供 `ManagedChromium`、`CDPClient`、`TelemetryCollector`、`MEDIA_READINESS_JS`、`summarize_media_readiness`、`resolve_fixture_paths`、`Browser.probe_media_readiness()`、`Browser.telemetry_snapshot()` 及 `UPLOAD_FILE` 基础执行能力）
- **`needs_design`**: `false`
  - **理由**：本单仅涉及 Python 核心决策引擎（`jev_ultrafast/model.py`）、Agent 循环与等待/预算控制（`jev_ultrafast/agent.py`、`jev_ultrafast/browser.py`、`jev_ultrafast/questions.py`）、独立终态断言引擎（`jev_ultrafast/verifiers.py`）及离线单元测试（`tests/test_policy_and_verifiers.py`），不涉及任何前端页面、UI 组件、视觉布局或交互原型变更（Web 服务底座归属 `JEV-3`，前端指挥台 UI 归属 `JEV-5`）。Gate 1 审批通过后可直接进入 `04-Dev`。

---

## 一、背景与目标

上游 `jev_ultrafast` 当前存在三项关键限制，无法直接支撑 `video_maker`（MiraShot）等长耗时异步 Web 应用的端到端冒烟测试：

1. **单一模型强耦合**：[`jev_ultrafast/model.py`](jev_ultrafast/model.py) 的 `choose()` 硬编码依赖 `TYPESAFE_API_KEY` 与 `https://api.typesafe.ai/v1/systemone`，缺少 OpenAI 兼容端点兜底，在无 TypeSafe 密钥或需要切换至 OpenRouter / Gemini / DeepSeek 时无法运行。
2. **短等待与硬编码步数预算**：[`jev_ultrafast/browser.py`](jev_ultrafast/browser.py) 中 `WAIT` 仅睡眠 `0.1s`，[`jev_ultrafast/agent.py`](jev_ultrafast/agent.py) 硬编码 `MAX_STEPS = 60` 且每次 `WAIT` 均消耗动作步数与决策调用预算（`MAX_STEPS * 2`），面对流式 AI 对话、Kafka 异步生图/生视频、成片导出等耗时数十秒至数分钟的场景极易烧光步数或误判 `blocked`；此外 `Agent.command("tick")` 尚未为 `UPLOAD_FILE` 自动绑定受控夹具文件。
3. **缺少独立终态断言引擎**：按照 Jev 核心铁律（`A DONE choice is not proof of success`），Agent 选择 `DONE` 仅代表策略自认为完成，必须有独立、只读、结构化的终态断言引擎结合真实 DOM、URL、`JEV-1` 遥测数据及媒体解码探针产出客观的 `PASS` / `FAIL` / `BLOCKED` 判定与逐条证据。

### 非目标（Non-Goals）

- 不实现 HTTP/SSE Web 服务、登录鉴权、CSRF/SSRF 防护或 SQLite 任务存储（归属 `JEV-3`）。
- 不新增 `video_maker` 业务专用测试脚本或硬编码站点步骤/字段值（测试模板库归属 `JEV-4`，且始终保持自然语言目标驱动）。
- 不修改前端指挥台静态页面与 JS 交互（归属 `JEV-5`）。
- 不在任何单元测试中调用真实付费模型 API。

---

## 二、功能需求与接口契约（FRD）

### 2.1 双模结构化决策后端（`jev_ultrafast/model.py` & `jev_ultrafast/questions.py`）

#### 1) 后端选择与配置解析

新增 `resolve_choice_backend(backend: str | None = None) -> str`，支持以下配置与环境变量：

| 环境变量 / 参数 | 说明 | 默认值 |
| --- | --- | --- |
| `CHOICE_BACKEND` / `backend` | 可选 `"auto"` / `"typesafe"` / `"openai_compat"` | `"auto"` |
| `TYPESAFE_API_KEY` / `TYPESAFE_MODEL` | TypeSafe SystemOne 密钥与模型 | `jev-latest` |
| `CHOICE_MODEL_API_KEY` | OpenAI 兼容决策端点密钥（未设置时回退 `TEXT_MODEL_API_KEY`） | 无 |
| `CHOICE_MODEL_BASE_URL` | OpenAI 兼容决策端点 Base URL（未设置时回退 `TEXT_MODEL_BASE_URL`） | `https://api.deepseek.com/v1` |
| `CHOICE_MODEL` | OpenAI 兼容决策模型名（未设置时回退 `TEXT_MODEL`） | `deepseek-chat` |
| `CHOICE_MODEL_REASONING` | 推理开关（未设置时回退 `TEXT_MODEL_REASONING`，`"none"` 关闭推理） | 同 `field_text` |
| `CHOICE_FALLBACK_ON_ERROR` | 设为 `"1"`/`"true"` 且 `backend="auto"` 时，TypeSafe 网络/5xx/429 运行时异常（`RuntimeError`）自动回退至 `openai_compat` | `false` |

选择语义：
- `"auto"`：若 `TYPESAFE_API_KEY` 非空则选 `"typesafe"`；否则若 `CHOICE_MODEL_API_KEY` 或 `TEXT_MODEL_API_KEY` 非空则选 `"openai_compat"`；两者皆空则抛出 `ValueError`（提示配置对应密钥）。
- `"typesafe"`：强制使用 TypeSafe，缺少 `TYPESAFE_API_KEY` 抛出 `ValueError`。
- `"openai_compat"`：强制使用 OpenAI 兼容决策器，缺少可用 API Key 抛出 `ValueError`。
- 其他非法值抛出 `ValueError`。
- **关键兼容性约束**：当 `TYPESAFE_API_KEY` 存在且 TypeSafe 返回非法响应（`ValueError`）时，**不**静默回退，保持 [`tests/test_agent.py`](tests/test_agent.py) 中所有 TypeSafe 严格校验契约不变。

#### 2) `openai_compat` 单轮结构化决策协议与强校验

- `choose(state, goal, history, *, backend=None, available_fixtures=None)` 保持向后兼容（旧调用 `choose(state, goal, history)` 签名不变）。
- 在 `openai_compat` 模式下：
  - 使用单次 `POST {base}/chat/completions`（`response_format={"type": "json_object"}`），系统提示词 `CHOICE_SYSTEM_PROMPT` 定义于 [`jev_ultrafast/questions.py`](jev_ultrafast/questions.py)。
  - 用户载荷包含 `goal`、`page`（`url`/`title`/`text[:6000]`）、`elements`（由 `action_space()` 生成的索引表）、`operations`（当前合法操作字典）、`targets`（各操作合法索引及当前值/状态）、`recent_actions`（最近 10 条历史）以及可选 `available_fixtures`（仅文件名列表）。
  - 严格解析模型返回 JSON 对象，允许键集：`{"operation", "target", "confidence", "operation_probabilities", "target_probabilities", "reason"}`。
  - **安全拦截红线**：
    - 显式拒绝包含任意自由选择器或代码字段（如 `selector`、`xpath`、`css`、`script`、`code`、`javascript`、`eval`）的响应，抛出 `ValueError`。
    - `operation` 必须精确命中当前 `operations` 集合。
    - 当 `operation in targets` 时，`target` 必须命中 `targets[operation]`（仅接受精确字符串，或非 `bool` 整数转字符串后命中索引表；越界索引、自由文本、CSS 选择器一律抛出 `ValueError`）。
    - 当 `operation not in targets`（控制操作如 `WAIT`、`SCROLL_UP`、`SCROLL_DOWN`、`DONE`、`BLOCKED`）时，`target` 必须为 `None` 或空。
  - **概率归一化与一致性复用**：
    - 新增 `normalize_probabilities(raw_probs, chosen, ids, *, confidence=None) -> dict[str, float]`：
      - 若模型提供 `operation_probabilities` / `target_probabilities`，校验所有键均属于合法 `ids`、值均为有限非负数（非 `bool`）且总和 `> 0`，缺失合法项补 `0.0` 后归一化使总和为 `1.0`，并确保 `probs[chosen]` 为最大值。
      - 若模型省略分布字典，基于合法 `confidence`（`[0, 1]` 有限数值，默认 `0.85`）在 `ids` 上构造归一化分布，使 `chosen` 严格为 argmax。
    - 最终将 `operation_answer` 与 `target_answer` 送入现有 `validate_choice(answer, ids)` 复用同一校验门禁，确保双模输出结构完全一致（返回字典字段与 TypeSafe 完全一致，并新增 `"backend": "typesafe" | "openai_compat"`，触发运行时回退时附加 `"fallback_from": "typesafe"`）。

---

### 2.2 长异步等待、预算控制与 `UPLOAD_FILE` 接入（`jev_ultrafast/agent.py`、`jev_ultrafast/browser.py`、`jev_ultrafast/questions.py`）

#### 1) 可配置任务预算与超时

扩展 `Agent.__init__`（全关键字参数且带向后兼容默认值，兼容现有调用与 `tests/test_agent.py` 中使用 `Agent.__new__(Agent)` 的测试夹具）：

```python
class Agent:
    def __init__(
        self,
        url,
        goals,
        *,
        record_dir=None,
        screenshots=False,
        max_steps: int = MAX_STEPS,          # 默认 60，支持 60 ~ 200+
        max_decisions: int | None = None,    # 默认 max_steps * 2
        timeout_sec: float | None = None,    # 默认 None（不限时），支持 60 ~ 900+
        choice_backend: str | None = None,   # 透传至 choose(..., backend=...)
        upload_files: str | Path | Sequence[str | Path] | dict[str, Any] | None = None,
        wait_min_sec: float = 0.5,           # 异步等待起始间隔
        wait_max_sec: float = 3.0,           # 异步等待上限间隔
        wait_backoff_factor: float = 1.5,    # 连续等待递增倍率
        max_consecutive_waits: int = 40,     # 连续无变化等待上限（防永久挂起）
        browser_kwargs: dict[str, Any] | None = None,  # 透传 JEV-1 Browser 参数
        verifiers: Sequence[dict[str, Any]] | None = None,
    ): ...
```

- 参数校验：`max_steps >= 1`、`max_decisions >= 1`、`timeout_sec > 0`（若指定）、`wait_min_sec >= 0`、`wait_max_sec >= wait_min_sec`、`wait_backoff_factor >= 1.0`、`max_consecutive_waits >= 1`。
- `state` 新增可观测字段：`max_steps`、`timeout_sec`、`stop_reason`（`None | "done" | "blocked" | "timeout" | "no_progress" | "wait_limit" | "step_budget"`）、`action_steps`、`wait_steps`、`consecutive_waits`、`verification`（独立断言结果，初始为 `None`）。
- 超时控制：在 `predict` / `act` / `tick` 检查已耗时是否超过 `timeout_sec`；超时时将 `status` 设为 `"blocked"`、`stop_reason` 设为 `"timeout"` 并安全停止，绝不执行额外突变动作。

#### 2) 智能递增异步等待（不烧干动作步数预算）

- [`jev_ultrafast/browser.py`](jev_ultrafast/browser.py)：`Browser.act(action, page, text=None, *, files=None, wait_sec=None)` 新增可选 `wait_sec: float | None = None`（默认保持 `0.1` 秒，保证直接调用 `Browser.act` 的旧代码行为不变）。
- [`jev_ultrafast/agent.py`](jev_ultrafast/agent.py)：
  - 当选定动作为 `kind == "wait"` 时：
    - 计算受控递增等待时长：`delay = min(wait_max_sec, wait_min_sec * (wait_backoff_factor ** consecutive_waits))`；若设置了 `timeout_sec`，将 `delay` 裁剪至不超过剩余超时时间。
    - 调用 `browser.act(action, page, wait_sec=delay)`（并兼容旧 Mock `browser.act` 签名：仅在 `wait_sec` 显式启用或支持时传递，避免破坏 `tests/test_agent.py` 中 `Mock` 断言）。
    - **步数预算分离**：`max_steps` 仅计非等待动作数（`action_steps`），`WAIT` 计入 `wait_steps` 与 `consecutive_waits`；决策预算检查仅计非等待决策（`len(decisions) - wait_steps >= max_decisions`），同时以 `max_consecutive_waits` 和 `timeout_sec` 作为硬边界，防止页面假死无限空等。
    - **重置机制**：只要观测到 `page_changed is True` 或执行了任意非等待动作，`consecutive_waits` 归零。
    - **防死循环保护保留**：连续 3 次非等待动作且 `page_changed is False` 时，依然置 `status = "blocked"`、`stop_reason = "no_progress"`。
    - `history` 条目在 `kind == "wait"` 时记录 `wait_sec`。
- [`jev_ultrafast/questions.py`](jev_ultrafast/questions.py)：
  - 在 `NEXT_ACTION` 中补充对长异步加载/流式生成/渲染任务使用 `WAIT`（而非过早 `BLOCKED`）以及在目标要求上传文件时使用 `UPLOAD_FILE` 的清晰指引。

#### 3) `UPLOAD_FILE` 端到端集成

- 当 `action["kind"] == "upload"` 时，按优先级解析待上传的受控夹具列表：
  1. `body.get("files")`（显式单步传入，保持 `JEV-1` 兼容）；
  2. `action.get("files")`；
  3. `Agent._resolve_upload_files(action)`（从 `Agent(..., upload_files=...)` 解析：支持单个路径、路径列表、或按标签子串/默认键 `"*"` 匹配的字典）。
- 解析出的路径交由 `Browser.act(..., files=files)` 内部通过 `JEV-1` 的 `resolve_fixture_paths(...)` 执行严格白名单目录与扩展名校验。
- 若三处均未提供文件，仍抛出 `ValueError("UPLOAD_FILE requires whitelisted fixture 'files' in the act request.")`。
- `state["history"]` 仅记录上传文件 basename（不暴露宿主机绝对路径）。

---

### 2.3 独立端到端终态断言引擎（`jev_ultrafast/verifiers.py`）

新建独立模块 [`jev_ultrafast/verifiers.py`](jev_ultrafast/verifiers.py)，完全只读、独立于 Agent 策略，支持 JSON 声明式规则列表（便于 `JEV-3`/`JEV-4` 持久化与配置化复用）。

#### 1) 支持的 6 类（8 种规则名）终态断言

| 规则 `type` | 关键参数 | 校验逻辑与客观证据 |
| --- | --- | --- |
| `url_contains` | `value: str`, `case_sensitive: bool = True` | 校验 `page["url"]` 包含目标子串；证据含实际 `url` |
| `url_regex` | `pattern: str`, `ignore_case: bool = False` | 正则匹配 `page["url"]`；证据含实际 `url` 与匹配组 |
| `text_present` | `value: str`（或 `values: list[str]`, `match: "all" \| "any"`）, `case_sensitive: bool = False`, `include_title: bool = True` | 校验可见 `page["text"]`（及可选 `title`）包含目标文本；证据含命中/缺失项 |
| `text_absent` | `value: str`（或 `values: list[str]`）, `case_sensitive: bool = False`, `include_title: bool = True` | 校验可见文本不包含禁用/报错文案；证据含意外命中项 |
| `element_visible` | `role: str \| None`, `label_contains: str \| None`, `label_regex: str \| None`, `value_contains: str \| None`, `min_count: int = 1` | 基于观测到的 `page["actions"]` / `action_space` 可访问元素匹配（严禁使用自由 CSS 选择器）；证据含匹配数量与元素摘要 |
| `no_uncaught_js_errors` | `include_console_errors: bool = False`, `ignore_patterns: list[str] = []` | 基于 `JEV-1` `telemetry["exceptions"]`（及可选 `console_events` 中 `level == "error"`）核验零未捕获异常；证据含异常计数与样本 |
| `no_http_5xx` | `ignore_url_patterns: list[str] = []`, `fail_on_loading_failed: bool = False` | 基于 `JEV-1` `telemetry["network_failures"]` 核验无 `status >= 500` 的 HTTP 错误（可选同时拦截非取消的 `loading_failed`）；证据含失败请求列表 |
| `images_decoded` | `min_ready: int = 1`, `require_visible: bool = True`, `allow_broken: bool = False`, `src_contains: str \| None`, `alt_contains: str \| None` | 基于 `JEV-1` `media["images"]` 校验目标图片 `complete && natural_width > 0`、`ready_count >= min_ready` 且（当 `allow_broken=False`）破图数为 0 |
| `video_playable` | `min_ready: int = 1`, `require_visible: bool = True`, `min_duration: float = 0.0`, `src_contains: str \| None` | 基于 `JEV-1` `media["videos"]` 校验目标 `<video>` 满足 `ready_state >= 2 && duration > min_duration && error is None` 且 `ready_count >= min_ready` |

#### 2) 公共 API 与总判定规则

- `evaluate_verifiers(rules, *, page, telemetry=None, media=None, agent_status=None) -> dict[str, Any]`：纯函数，不依赖真实浏览器，便于单测与离线回放。
- `verify_browser(browser, rules, *, agent_status=None, page=None, telemetry=None, media=None) -> dict[str, Any]`：对真实 `Browser` 执行一次只读 `browser.observe(screenshot=False)`（若未传入 `page`）、读取 `browser.telemetry_snapshot()`，并仅在规则包含 `images_decoded` / `video_playable` 时按需调用 `browser.probe_media_readiness()`，随后调用 `evaluate_verifiers(...)`。
- `Agent.verify(self, rules=None) -> dict[str, Any]`：调用 `verify_browser(...)` 并将报告写入 `self.state["verification"]`；当 `Agent(..., verifiers=[...])` 配置了断言规则且 `Agent.run()` 到达终态时自动执行独立核验。
- **总判定（`verdict`）严格遵循 Jev 铁律**：
  - 规则配置非法（未知 `type`、缺失必填字段、无效正则）→ 立即抛出 `ValueError`。
  - 规则列表为空 → 返回 `verdict="FAIL"`、`passed=False`（说明 `No verifier rules supplied; DONE alone is not proof of success`），绝不因 `agent_status == "done"` 误判 `PASS`。
  - `agent_status == "blocked"` → 仍执行全部断言收集诊断证据；若存在未通过断言，返回 `verdict="BLOCKED"`、`passed=False`；若全部断言通过，返回 `verdict="PASS"`、`passed=True`（以独立终态事实为准，同时保留 `agent_status="blocked"` 供审计）。
  - `agent_status != "blocked"` → 全部断言通过返回 `verdict="PASS"`、`passed=True`；任一断言失败返回 `verdict="FAIL"`、`passed=False`（即便 `agent_status == "done"`）。
- 输出结构：
  ```python
  {
      "verdict": "PASS" | "FAIL" | "BLOCKED",
      "passed": bool,
      "agent_status": str | None,
      "summary": {"total": int, "passed": int, "failed": int},
      "results": [
          {
              "index": int,
              "type": str,
              "passed": bool,
              "message": str,
              "evidence": dict[str, Any],
          }
      ],
  }
  ```

---

## 三、分步实施计划

| 步骤 | 改动文件 | 核心内容与依赖 | 验证方式 |
| --- | --- | --- | --- |
| **Step 1** | [`jev_ultrafast/questions.py`](jev_ultrafast/questions.py) | 扩充 `NEXT_ACTION`（长异步任务 `WAIT` 与 `UPLOAD_FILE` 指引），新增 `CHOICE_SYSTEM_PROMPT` 与默认等待/预算常量 | `uv run ruff check jev_ultrafast/questions.py` |
| **Step 2** | [`jev_ultrafast/model.py`](jev_ultrafast/model.py) | 实现 `resolve_choice_backend()`、`normalize_probabilities()`、`_choose_openai_compat()` 与 `choose(..., backend=..., available_fixtures=...)` 双模路由与严格索引/概率校验 | `uv run pytest -q tests/test_agent.py` |
| **Step 3** | [`jev_ultrafast/browser.py`](jev_ultrafast/browser.py)、[`jev_ultrafast/agent.py`](jev_ultrafast/agent.py) | `Browser.act` 支持 `wait_sec`；`Agent` 支持 `max_steps`/`max_decisions`/`timeout_sec`/`choice_backend`/`upload_files`/`browser_kwargs`/`verifiers`、受控递增异步等待（不烧干 `max_steps` + `max_consecutive_waits` 防挂死）、`UPLOAD_FILE` 夹具自动解析与 `Agent.verify()` | `uv run pytest -q tests/test_agent.py tests/test_browser_runtime.py` |
| **Step 4** | [`jev_ultrafast/verifiers.py`](jev_ultrafast/verifiers.py)（新建）、[`jev_ultrafast/__init__.py`](jev_ultrafast/__init__.py)、[`.env.example`](.env.example) | 实现 6 类（8 种规则）独立只读终态断言器 `evaluate_verifiers` / `verify_browser`；导出新公共符号；在 `.env.example` 补充 `CHOICE_BACKEND` / `CHOICE_MODEL_*` 注释说明 | `uv run ruff check .` |
| **Step 5** | [`tests/test_policy_and_verifiers.py`](tests/test_policy_and_verifiers.py)（新建） | 编写全离线单测：双模决策选择与回退、`openai_compat` 越界索引/非法字段拦截与概率归一化、长异步等待递增与防烧步数/超时/`UPLOAD_FILE`、全部 6 类断言器正反例与 `PASS`/`FAIL`/`BLOCKED` 判定 | `uv run pytest -q tests/test_policy_and_verifiers.py` |
| **Step 6** | 全量门禁验证 | 执行完整质量门禁并核验向后兼容性 | `uv run ruff check . && uv run pytest -q && node --check jev_ultrafast/static/app.js && uv build && git diff --check` |

---

## 四、验收标准与风险控制

1. **全量质量门禁全部通过**：
   - `uv run ruff check .`
   - `uv run pytest -q`（原有 `tests/test_agent.py`、`tests/test_browser_runtime.py` 与新增 `tests/test_policy_and_verifiers.py` 全部离线通过，零付费 API 调用）
   - `node --check jev_ultrafast/static/app.js`
   - `uv build`
   - `git diff --check`
2. **安全与架构红线**：
   - 双模决策器均严格通过 `validate_choice` 校验，模型绝不可输出自由选择器、坐标或可执行脚本。
   - 浏览器写操作绝不盲重试，依然先记录执行日志再观测结果。
   - `DONE` 不等于通过，独立终态断言器以只读方式核验真实页面、遥测与媒体解码状态。
3. **PR 目标**：提向 `ZenWayne/jev-ultrafast` 的 `main` 分支。

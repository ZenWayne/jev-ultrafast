# Jev Ultrafast

Read README.md before editing. Keep the loop small: page -> indexed elements -> operation + target -> execution.

- The input is one natural-language goal. Do not add site-specific plans or hardcoded field values.
- TypeSafe chooses an operation and operation-specific target heads in one request. Consume only the selected operation's target.
- Targets must map to observed elements and supported operations. Never let the model emit selectors or executable code.
- TYPE_TEXT invokes the text LLM. Cache a stale retry's value only while its entire helper input is identical.
- Never retry a browser mutation. Log execution before observing its result.
- Screenshots are optional; the model does not consume them. Keep demonstration footage at its original speed.
- Keep credentials server-side and .env ignored. Tests must not call paid APIs.
- Verify actual final outcomes independently. A DONE choice is not proof of success.
- Keep examples, README claims, raw evidence, and model-call counts consistent.
- Do not commit or push unless the user requests it.

Checks: uv run ruff check ., uv run pytest, node --check jev_ultrafast/static/app.js, uv build.

<!-- baton:workflow:start -->
## 研发工作流与全局基类规范（由 Baton 统一托管）

> 本区块由 Baton 统一维护（支持根目录软链 `AGENTS.md -> .baton/upstream/templates/scaffold/agents_block.md` 或由 `baton init` / `baton workflow sync` 托管同步），请勿手动修改标记内内容；项目专属规范请按下方虚接口拆分至 `.baton/workflow.yaml`、`docs/dev-rules/` 与可选 `docs/workflow/` 叠加层。

### 1. 全局不可覆写基类规则

- **单一工作流入口（`baton wf` / `scripts/wf`）**：
  - 收到 `workflow ...` / `wf ...` 或进入自动化阶段时，运行 `scripts/wf <args...>`（或 `baton wf <args...>`）一次性组装「内嵌标准规范 + `.baton/workflow.yaml` 项目配置 + 可选 `docs/workflow/` 叠加层」上下文；首错即停等待确认，组装成功则按绑定参数直接执行。
  - `04-Dev`（`scripts/wf del`）默认启用 **3 轮全新 Subagent 独立代码审查与修复闭环**（可由 `.baton/workflow.yaml` `defaults.dev_review_rounds` 调整；0 新增成立 finding 提前收敛）。
- **全局授权红线**：
  - 开发任务在 `.worktree/<name>` 独立功能分支进行；禁止擅自推送默认主干（`main`/`master`）、强推或开启未经授权的自动合并。
  - 生产部署、数据库迁移、配置/密钥与数据操作须针对明确目标和动作单独授权。
- **Plane + Baton 看板联动**：
  - 需求与待办通过 `baton tracker` 登记至 `01-Backlog` 并由看板驱动流转；前置依赖通过 `blocked_by` 关联，上游进入 `07-Release` 及之后阶段自动解锁下游。
  - Agent 环境中禁止通过 `baton tracker move` 将卡片移入高危列 `07-Release`、`08-Verify-Live`、`09-Done`。

### 2. 项目分域规范虚接口表（`docs/dev-rules/`）

启动任意需求、设计、编码或审查任务前，Agent **必须先加载** `.baton/workflow.yaml` 与 `docs/dev-rules/README.md`（若存在），并在涉及对应领域时必读以下固定契约路径（**存在即生效**，禁止将多领域规则堆砌在单文件中）：

| 固定契约路径 | 触发时机与职责范围 |
| --- | --- |
| `.baton/workflow.yaml` | **每次启动必读**：项目技术栈、远端双推配置、构建/测试执行策略（如 `local` / `forgejo-ci-only`）与审修轮次 |
| `docs/dev-rules/README.md` | **每次启动必读**：项目共同规范与分域规范总索引；其余细分领域文档由此按触发条件索引展开 |
| `docs/dev-rules/build.md` | 涉及构建、依赖管理、测试执行、容器/CI 流水线或宿主编译隔离红线时必读 |
| `docs/dev-rules/architecture.md` | 涉及模块划分、架构分层、框架边界、跨服务契约或状态机设计时必读 |
<!-- baton:workflow:end -->

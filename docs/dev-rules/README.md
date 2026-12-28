# 项目开发规范（内网端到端 Browser 测试指挥台 — `jev-ultrafast`）

## 1. 项目定位与仓库边界（全局铁律）

- **定位**：基于 `browser-use/jev-ultrafast`（原子 DOM 快照 + 单轮选项/目标决策的高速浏览器 Agent）构建**内网可登录的 Web 端到端浏览器冒烟与人工发令测试平台**，重点支持对 `video_maker`（MiraShot）等复杂异步 Web 应用的视频制作全流程做**真端到端（E2E）测试**。
- **PR 目标仓库铁律**：
  - 本仓库是 GitHub Fork（`ZenWayne/jev-ultrafast`），所有 PR 必须提向 `--repo ZenWayne/jev-ultrafast --base main`，**严禁向上游 `browser-use/jev-ultrafast` 发起 PR**。
- **跨仓库边界**：
  - 本仓库独立演进，**严禁在任务中修改 `/home/wayne/tools/video_maker` 或其他业务仓库代码**。

## 2. Jev 核心架构原则（保持高速与安全）

- **观测索引驱动，禁止模型输出任意代码/选择器**：
  - 保持 `page -> indexed observed elements -> operation + target -> freshness/occlusion check -> execution` 核心闭环；模型绝不直接生成 CSS/XPath 选择器、坐标、Shell 命令或可执行 JS。
- **禁止盲重试浏览器写操作**：
  - 在观测执行结果前先记录动作（log before observe）；页面过期（`StalePage`）时重新观测并决策，绝不盲目二次点击同一突变动作。
- **独立终态验证（`DONE` 不等于测试通过）**：
  - Agent 选择 `DONE` 仅代表策略认为目标完成；端到端冒烟测试必须通过**独立的只读终态断言（Independent Verifiers）**核验真实 DOM、URL、控制台无致命错误、网络无 5xx、以及图片/视频真实解码就绪（如 `img.naturalWidth > 0`、`video.readyState >= 2 && video.duration > 0`）。
- **内网安全与凭据隔离**：
  - 支持内网（LAN / Tailscale / Local K3s NodePort）访问时，必须强制启用服务端会话登录鉴权（`HttpOnly` 签名 Cookie + CSRF 校验 + 登录限流）与受测目标 URL 白名单/SSRF 防护（放行显式配置的内网测试栈与受测站点，拦截云元数据地址 `169.254.169.254` 等未授权目标）。
  - 所有模型密钥（`TYPESAFE_API_KEY`、`TEXT_MODEL_API_KEY`）与受测系统测试账号密码一律保存在服务端受控存储/环境变量中，绝不回显到前端 HTML 或接口响应。
- **测试不调用付费 API**：
  - 所有自动化单元测试（`uv run pytest`）必须通过本地 Mock / 假 CDP 会话或本地静态夹具验证，严禁在单测中发起真实付费模型请求。

## 3. 代码质量门禁

- 提交前必须同时通过：
  - `uv run ruff check .`
  - `uv run pytest -q`
  - `node --check jev_ultrafast/static/app.js`（若新增前端构建工程则同步通过其 `typecheck && lint && build`）
  - `uv build`
  - `git diff --check`

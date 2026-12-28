# 内网 Web 端到端 Browser 测试指挥台（`jev-ultrafast`）演进路线图

- 日期：2026-12-28
- 仓库：`ZenWayne/jev-ultrafast`（本地路径 `/home/wayne/tools/jev-ultrafast`，Plane 项目 `JEV`）
- 目标：将上游仅限本机回环（`127.0.0.1:8766`）和桌面 Chrome 弹窗授权的 `jev-ultrafast` Demo，升级为**内网（LAN / Tailscale / 本地 K3s）随时登录发令的 Web 端到端浏览器测试平台**，支持自然语言发测试指令以及 `video_maker` 视频制作全链路端到端冒烟测试。

---

## 一、从上游 Demo 到内网 E2E 测试台的 5 层演进

```text
[JEV-1] 受管无头/CDP Chromium 运行时、持久化登录态 Profile、文件上传与 Console/Network/Media 遥测采集
   │
   ▼ (blocked_by JEV-1)
[JEV-2] 双模决策引擎（TypeSafe SystemOne + OpenAI 兼容结构化决策兜底）、长异步等待与独立 E2E 终态断言器
   │
   ▼ (blocked_by JEV-2)
[JEV-3] 内网登录鉴权 Web 服务底座（0.0.0.0/Tailscale 绑定、Session/CSRF/SSRF 防护、SQLite 任务历史与 SSE 实时流）
   │
   ▼ (blocked_by JEV-3)
[JEV-4] 受测环境配置与端到端冒烟指令模板库（内置 video_maker 登录→建项目→AI 对话确认→生图/生视频→时间轴预览导出套件）
   │
   ▼ (blocked_by JEV-4)
[JEV-5] 内网 Web 测试指挥台 UI（登录页、自然语言发令台、实时画面与编号叠加监控、异常/断言报告面板与本地 K3s 常驻清单）
```

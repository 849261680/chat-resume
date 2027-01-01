---
name: verify
description: ChatResume 功能变更提交或交付前，以及验收或复现问题时使用。按实际入口验证正常、失败和恢复。
---

在哪里改，就在哪里实证。功能变更在同一开发环境启动本次实际候选。Codex 云端实证通过即可提交 PR，照常走 CI、独立审查和自动发布。提交 PR 或合并均不要求登录项目生产环境、访问私人电脑或追加人工生产业务实测。

先读 [功能地图](features/README.md) 和所有受影响的卡，写下入口、开关、预期结果和需要的证据。没有对应卡时按实际入口补验。

纯文档变更核对适用范围、链接和候选 SHA，跑相关免费检查，列明未运行的层级，不据此推断产品行为。

## Launch / Doctor

在独立 Linux 工作树根目录使用 Python 3.11、Node 24。不要带入 .env、生产数据、密钥或个人会话。首次运行前安装锁定依赖。

```sh
uv sync --project backend --python 3.11 --locked --extra dev
(cd frontend && npm ci && npx playwright install --with-deps --only-shell chromium)
git rev-parse HEAD
git status --short
backend/.venv/bin/python .agents/skills/verify/verify.py
```

核对 summary.json 的 commit 和目标 SHA。未提交时附差异摘要，提交后重验。脚本检查端口和配置，重新构建 Next.js，并通过 `frontend/e2e/resume/run.sh` 启动 127.0.0.1 的前端 13000 和 FastAPI 18080。确认健康检查、注册页、临时 SQLite 迁移和合成账号登录均成功。端口占用时查明实例或等待释放，禁止复用未知服务。脚本使用本地模型和邮件替身。

## Drive

从用户实际入口走通正常路径，再主动触发至少一个相关边界并验证恢复。页面用浏览器，纯 API 用服务请求。保存后刷新、回读或核对下载内容。四条默认路径或单测漏掉本次行为时，必须另跑卡片命令或补充操作。失败保留首次结果，修复并补回归，重跑原路径、边界和相关测试。

逐项标明 mock 和 fixture。若功能依赖外部服务、真实网站或模型，在开发环境按[外部边界](features/README.md#合并前看什么)实测可访问且已授权的真实依赖。第三方实站与项目生产部署要区分。必要条件缺失标 BLOCKED，替身结果只覆盖模拟路径。

## Evidence / Cleanup

保留末行指向的私有 summary.json 和脱敏记录（SHA、实例、开关、模拟项、命令与退出码、操作、预期和实际 DOM、请求状态或回读结果）。关联同 SHA 的 CI 作业；无断言、漏跑或跳过不能算通过。按地图区分 FAIL 和 BLOCKED。不要公开原文、凭据、截图、轨迹或数据库。

脚本退出时停止自己启动的服务并清理临时库和上传。手动启动的实例按 PID 回收，确认端口释放，保留摘要和失败证据。

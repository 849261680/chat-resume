---
name: verify
description: ChatResume 所有功能变更提交或交付前，以及用户要求验收或复现问题时使用。
---

先核对当前功能开关，写出本次改动的用户入口、操作和预期结果。在独立 Linux 工作树使用合成数据和隔离库，禁止访问真实用户数据。

首次准备使用 CI 的 Python 3.11、uv、Node 和 Chromium。依赖已按锁文件安装时直接跳到验证命令。不要复制本地 .env 或生产配置。

```sh
uv sync --project backend --python 3.11 --locked --extra dev
(cd frontend && npm ci && npx playwright install --with-deps --only-shell chromium)
```

从仓库根目录运行基础回归，核对退出码和末行私有 summary.json 中的每条流程。

```sh
backend/.venv/bin/python .agents/skills/verify/verify.py
```

脚本启动 Next.js、FastAPI 和临时 SQLite，使用本地模型 fixture。四条浏览器路径覆盖简历确认、拒绝、并发冲突和续写失败。离线 Eval 和 OpenEvals 接口测试不评价真实模型质量。

## 验证本次改动

1. 自行启动包含改动的应用，从用户实际使用的入口完成正常流程。页面用浏览器操作，纯 API 用真实服务请求。检查可见结果，涉及保存时再刷新或回读核对。
2. 主动尝试至少一个相关边界，如中途取消、重复操作或状态冲突，检查失败提示、数据和恢复路径。例如在默认面试历史页打开记录，再访问不存在的记录，确认提示读取失败、不显示上一条回答，返回有效记录后可恢复。
3. 已有路径覆盖时直接复用。缺失时用 Playwright 或手动操作补验，不能仅凭固定四项或单测通过。`frontend/e2e/interview-session.spec.ts` 需要在隔离构建时设置 `NEXT_PUBLIC_INTERVIEWS_ENABLED=true`，它模拟了 API，不能证明默认历史页或真实落库行为。
4. 失败时保留首次结果，修复并补回归，重跑原入口、边界和相关测试。失败、缺测或跳过均不能标为通过。

交付时分别记录正常和边界场景的预期与实测、命令、退出码、模拟项和未覆盖范围。仅分享脱敏摘要，禁止上传原始日志、浏览器轨迹或数据库。未经明确授权和预算不得调用计费模型，参见 docs/agent-eval.md。发布前仍须通过完整 CI。

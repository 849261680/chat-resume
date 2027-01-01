---
name: verify
description: 验证 ChatResume 的上传、对话、确认落库、拒绝与冲突恢复。用户要求验收、复现回归或修改简历流程后使用。
---

在仓库根目录的独立 Linux 工作树运行。先把用户报告的问题写成可观察的结果，选出能复现它的测试。已有四条浏览器路径无法覆盖时，追加对应的 pytest 或 Playwright 用例并单独运行，不能用默认通过代替。

首次准备使用 CI 的 Python 3.11、uv、Node 和 Chromium。依赖已按锁文件安装时直接跳到验证命令。不要复制本地 .env 或生产配置。

```sh
uv sync --project backend --python 3.11 --locked --extra dev
(cd frontend && npm ci && npx playwright install --with-deps --only-shell chromium)
```

执行以下命令，读取末行给出的私有 summary.json，核对退出码和每条流程。

```sh
backend/.venv/bin/python .agents/skills/verify/verify.py
```

- pytest 检查工具门禁和 OpenEvals 接口，离线 Eval 检查固定合成案例。两者都不评价真实模型质量。
- 浏览器使用新构建的 Next.js、真实 FastAPI、迁移后的临时 SQLite 和本地模型 fixture。确认上传后预览未落库、接受后仅保存一次、刷新拒绝后原文保持、双窗口冲突不丢草稿、续写失败不显示完成。
- 任一阶段非零、缺测或跳过均阻断验收。先看失败阶段，按 CI 命令在隔离环境复现。保留首次失败，修复后重跑。仅分享摘要，禁止上传原始日志、浏览器轨迹或数据库。
- 报告提交、命令、退出码、用户可见结果和未覆盖范围。真实 Agent 和 Judge 另需明确授权与预算，参见 docs/agent-eval.md。发布前仍须通过完整 CI。

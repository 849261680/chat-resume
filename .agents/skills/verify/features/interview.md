# 面试历史与报告

默认只读。注册后进 `/zh/interviews`，空列表 → `?session=999999` → 返回。检查 404、可见重试提示、无旧内容、恢复空列表且无写请求。若涉及已有记录，用合成历史点入问答并刷新核对。

```sh
bash frontend/e2e/resume/run.sh --grep '面试历史从失效链接' --retries=0
(cd backend && DATABASE_URL=sqlite:// SECRET_KEY=isolated-synthetic-only-testing-key-123 .venv/bin/python -m pytest -q tests/test_api_e2e.py -k 'archived_interviews_cannot_charge or report_failure_retry_and_cache')
```

启用版另用无凭据的隔离工作树，在 frontend 下执行。用 localhost 匹配测试 Cookie，两个终端分别启动和驱动。

```sh
NEXT_PUBLIC_INTERVIEWS_ENABLED=true NEXT_PUBLIC_API_URL=http://127.0.0.1:18082 npm run build
npm run start -- --hostname 127.0.0.1 --port 13002
# 另一终端
BASE_URL=http://localhost:13002 npm run e2e -- interview-session.spec.ts --grep '无报告卡片可以生成报告|report retries after interrupted stream' --retries=0
```

点“生成报告”，观察生成中 → 查看报告。中断、错误或终态不符时显示未评估、没有分数，允许重试，成功后才可打开。这里浏览器模拟 API；后端测试另查失败不落评级、重试缓存及关闭时不能收费。不要把启用版当作默认页面，结束后停止服务。

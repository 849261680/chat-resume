# 简历 Agent 本地追踪

仅在无真实凭据的隔离工作树中运行。先按项目 verify 构建前端。以下命令只为本次 Gateway 模拟测试启用本地 SDK span。使用 Bash 和 jq 从标准错误中过滤追踪记录，避免混入普通日志。

```bash
umask 077
spans=$(mktemp)
RESUME_LOCAL_TRACE=1 RESUME_E2E_GATEWAY=1 bash frontend/e2e/resume/run.sh \
  --grep 'English edit is reviewed and saved in one tab' --retries=0 \
  2> >(jq -Rc 'fromjson? | objects | select(.object == "trace.span" or .object == "trace.start_failed")' > "$spans")
wait
jq -s 'group_by(.trace_id)[] | map({trace_id,id,parent_id,span_data,error})' "$spans"
```

- 同一会话的 `trace_id` 为 `trace_` 加服务端会话 ID 的 SHA-256 前 32 个十六进制字符。用 `parent_id` 找到本次 `agent.run`，用 `call` 匹配工具与确认。模型尝试的 `usage_id` 和 `usage_request_id` 对应本地 `ai_usage.id` 和 `request_id`，价格版本保留在账本。测试退出会清理临时库。
- `session.decision` 表示授权后入队或暂存。拒绝为 `confirmed=false`，重复为 `duplicate`，未授权不关联会话。只有 `resume.commit` 完成才表示实时正文提交。恢复时结合 `session.commit` 和 `session.resume.applied` 判断。运行失败或取消不撤销此前已提交的内容。
- `trace.start_failed` 表示观测启动失败。导出或写入失败可能缺失记录，不能据此判定业务结果。默认关闭，无远程导出。若手动导出过变量，执行 `unset RESUME_LOCAL_TRACE` 并重启本地服务。

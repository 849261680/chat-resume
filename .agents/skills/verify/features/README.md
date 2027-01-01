# 选卡和证据

按用户旅程选择全部相关卡。跨功能改动要沿同一份合成简历贯穿验证，几个独立测试不能证明同一记录的端到端结果。

1. [上传、预览与 PDF](documents.md)
2. [JD 分析、确认与拒绝](review.md)
3. [流式中断与恢复](stream.md)
4. [并发编辑与保存](saving.md)
5. [面试历史与报告](interview.md)

在独立工作树根目录执行卡片命令。先按上级 SKILL.md 构建默认版本。每次 run.sh 启动新实例和数据库，串行执行。自定义 Playwright 用例可将文件名追加给 run.sh，用唯一的 --grep 选中它，检查实际执行数量。

## 合并前看什么

- **自动检查**。面向 main 的 PR 查看 CI 两个作业的后端核心单测、basedpyright、前端类型检查、模块测试、HTTP 客户端检查和构建。Resume model evaluation 的 offline 自动检查工作流权限、预算和密钥隔离。提交 PR 前仍须在开发环境按卡实测，保留同一候选 SHA 的证据。
- **按需完整检查**。在 Actions → Run workflow 选择对应工作流和候选分支，核对运行 SHA。CI 执行全量后端测试、PostgreSQL 空库迁移、Chromium、上传与 PDF、API 重启和 PostgreSQL 故障恢复及并发决策检查。Resume model evaluation 保持 live 关闭可跑完整离线测试及两套模拟评测。固定分支 verify 作业不能代替 PR 检查。
- **人工审查**。模型、提示词或工具选择变化需同候选 SHA 的已授权实模证据，检查模型、预算、案例、重复次数、工具、状态及 Judge 结果。见 [Agent Eval](../../../../docs/agent-eval.md)。受保护的 resume-eval 环境只允许已启用的受保护 main 手动请求 live，不能提前证明候选。合并前若无独立授权的候选结果，标 BLOCKED，不借合并触发验证。
- **外部边界**。涉及真实登录、供应商或流式代理时，先确认专用低权限 QA 身份、合成数据、授权环境及费用边界，再验证相关真实路径。缺条件标 BLOCKED。发布后的 Production check 独立监控同 SHA 部署健康、公共接口及匿名 Chrome 路径，不计入本次业务实证。不得把模拟响应、匿名检查或旧 SHA 当作本次外部证据。

按层记录结果。断言与预期冲突为 FAIL；必要层缺证据为 BLOCKED，不能自行勾选通过。仅验收文档或测试变更不默认调用外部模型。

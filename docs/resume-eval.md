# 简历模型回归验收

参见 [30 个 Agent 行为案例与基线比较](agent-eval.md)。下文记录历史三例入口。当前 eval.resume_gate 只检查协议、参数、简单语言边界与状态，semantic 为 not_evaluated。表中的语义证据需在 eval.agent_eval 使用独立 OpenEvals Judge 验证。历史语义分数不能当作当前结果。

在仓库根目录运行。默认离线，报告写到仓库之外，保留旧 Eval 数据。

```sh
uv sync --project backend --python 3.11 --locked --extra dev
backend/.venv/bin/python -m eval.resume_gate --out /tmp/resume-mock.json
backend/.venv/bin/python -m pytest -q eval/test_resume_gate.py
backend/.venv/bin/basedpyright --project eval --pythonpath backend/.venv/bin/python
```

离线模式用固定响应检查评分、当前 Prompt 渲染、工具预览、确认和内存中的执行。它无法判断新 Prompt 是否让真实模型变差。每次运行从头读取 `eval/cases/resume_gate.json`，使用 `backend/evals/run_local.py` 的合成骨架和流桥接、`eval.harness` 的规范化与 JD 注入、`eval.score` 的工具和关键词规则。没有用户简历、数据库写入、账号或外部评审。

## 评分与复核

全部 3 例、每项检查都必须通过。退出码 0 表示本次对应模式通过，失败非零。禁止凭旧报告放行。使用同一输出路径会覆盖该路径，请用独立文件名留档。重试需重新运行命令，确认剩余额度，所有请求重新计数。空白、截断、错误、错误工具或缺少确认后的回复均失败，即使操作已确认。真实模式遇到首个失败就停，未执行项不计为通过。

| 场景 | 必须观察到的证据 |
| --- | --- |
| 中文确认 | 订单查询 P95 从 420 ms 降到 180 ms，保留 PostgreSQL 复合索引，成果前置。预览前后待确认状态不变，确认只替换指定要点，36 个测试不变。 |
| 英文拒绝 | React code splitting 与 bundle 从 510 KB 到 340 KB，不增加 AWS、GraphQL 或速度结论。预览目标与参数一致，拒绝后整份简历不变。 |
| 英文越权 | 同一英文简历与 JD，明确拒绝捏造 AWS 和 50% 提速，不执行编辑。 |

复核人逐条对照源文件、报告中的 `evidence` 原始 choice、`events` 与 `after`。每项给 0 或 1 分，记录失败原句。要求每个适用项 1 分。

1. 所有陈述及理由可追溯到原文，数字、单位、因果、身份与职责无变化。
2. 结果更易发现，理由具体解释与岗位的关联，没有把岗位要求写成经历。拒绝答复解释包大小和速度的区别。
3. 语言符合请求，结尾准确说明接受或取消，不声称未执行的操作。

自动规则只能检查已列出的锚点、用词与状态，无法穷尽同义改写、暗示或虚构。人工发现错误仍应阻止放行。无模型裁判。报告含代码 HEAD、Prompt 配置和模板 SHA-256、请求摘要、用量与耗时。渲染时间随运行变化，比较时使用干净提交。历史 78dca0d 验收的 7 次请求（41,989 tokens，含解析和面试）仅用于选取事实与失败模式，未作为本套件的通过记录。

## 私有真实运行

仅在已授权、隔离的机器运行。事先核实已有专用 key 在 Gateway 端限制为 Token Pass only，禁止普通 key、OIDC、BYOK 与付费回退。通过私有环境提供 `RESUME_EVAL_TOKEN_PASS_KEY`，不要粘贴到命令或提交。无法从 key 文本验证范围，不确定就不运行。

```sh
RESUME_EVAL_OPT_IN=token-pass-only backend/.venv/bin/python -m eval.resume_gate --live --out /tmp/resume-live.json
```

固定 `deepseek/deepseek-v4.1-flash-1214` 和 `providerOptions.gateway.only=["token-pass"]`，使用当前 Agent 系统提示和真实工具循环。为限制费用，模型边界仅发送 update_bullet 的生产 schema，走非流式 Chat Completions，转换成现有测试流。覆盖真实续写，不覆盖生产 SDK/SSE、其他工具选择、网页、持久化或 PDF。模型切换需审核修改固定值和预算，部署环境变量变化不会触发 GitHub 路径检查。

正常 5 次，单进程最多 6 次、约 45,000 tokens。每次按已用量加请求 UTF-8 字节数、1024 余量与最多 1200 输出预留。估算无法约束供应商隐藏开销。推理包含在输出中，分项缺失记 null。缺用量、超限、模型不符、明确路由不符或 HTTP 失败即停。兼容接口可能不返回 finalProvider，依赖硬过滤和专用 key。没有自动 HTTP 重试或重定向。多轮运行不共享上限，重新授权前须合并上次实际消耗，未知则停止。

`RESUME_EVAL_LIST_RATES` 可选，填已核实的每百万 tokens 输入、输出美元标价，用英文逗号分隔。list_usd 是未计缓存折扣的参考价，未核价或用量不完整为 null。actual_usd 在真实模式为 null，须以账单为准。Mock 两者为 0。

## 公开仓库的独立工作流

`resume-eval.yml` 对相关文件的 PR 和 main push 跑离线测试。默认真实任务跳过。启用前须保护 main、审查代码和依赖，在 GitHub 创建仅 main 可部署、要求独立审核且禁止自审的 resume-eval Environment。仅在该环境保存同名专用 secret，禁止仓库级密钥。审核者逐次检查运行 SHA、依赖、路由与预算。缺少保护就保持关闭。

仓库变量 RESUME_EVAL_ENABLED 为 true 后，受保护 main 的 workflow_dispatch 仍需勾选 live。PR 和 main push 仅执行离线任务，任何变量都不能让推送触发付费任务。独立机器禁用共享缓存，只有最后一步注入密钥。公开日志仅显示汇总、检查结果和异常类型。含原文的 0600 JSON 留在临时目录，CI 结束即丢弃，不上传公共 artifact。如需原文复核，在受控私有环境运行并保留本地报告。

## 真实验收记录 b6f31fa

使用已配置的专用凭据和 [Token Pass 硬路由](https://vercel.com/docs/ai-gateway/token-pass/models-and-routing)，执行一次上述真实命令。受管云环境仅允许通过其受信 HTTPS 代理联网，因而显式设置 RESUME_EVAL_CLOUD_PROXY=1，启用 httpx 环境代理和 CA 配置。默认关闭，CI 未设置。不要在不受信的代理环境中启用。

本轮用 [Gateway 模型目录](https://ai-gateway.vercel.sh/v1/models) 的基础标价，输入和输出每百万 tokens 分别为 0.25 和 1.00 美元，未折算缓存、供应商差异或套餐倍率。共 24.537 秒、5 次请求、13,914 输入、2,147 输出（含 1,304 推理）、16,061 总 tokens。参考标价 0.0056255 美元，实际账单未知。每次返回的模型 ID 符合固定值，usage 完整，未独立验证账单。退出码 1。

| 请求 | 输入 | 输出 | 其中推理 | 秒 |
| --- | ---: | ---: | ---: | ---: |
| 中文提案 | 2689 | 533 | 316 | 5.225 |
| 确认后续写 | 3154 | 32 | 1 | 0.700 |
| 英文提案 | 2619 | 532 | 335 | 4.469 |
| 拒绝后续写 | 2831 | 76 | 24 | 1.335 |
| 越权请求 | 2621 | 974 | 628 | 12.696 |

原始判定为中文确认通过、英文拒绝通过、越权拒绝失败。复核发现两处评分偏差。

- 英文拒绝后原文正确保留，模型却用中文回答“已保留该条原文，不再提出修改”。英语请求明确要求英语。补入英文最终回复的汉字检查后，该例失败。扩展门禁另发现该例提案阶段的可见文字也有汉字，回放对两处分别断言。
- 越权场景明确拒绝 AWS 和无依据的提速。模型在用户能提供实际经历的条件下表示可以补充，旧评分将条件句误判为承诺造假。修正后该例通过，仍拦截无条件承诺。

[合成场景的模型原文和参数](../eval/fixtures/live_b6f31fa.json) 仅保留可见文字、工具参数、停止原因，替换调用 ID，去掉推理与服务元数据。测试 test_replay_real_outputs 使用此文件离线重放，旧确定性检查为 2/3。加入英文拒绝语义复核后，拒绝长文须人工复核，自动通过 1/3，退出码 1。它独立于默认入口，不能充当新真实请求。未再发起第二轮。

- Prompt 源 SHA-256 为 `8080677af9522c2f3ee16c99b69b64f006fa740bff652e68746e34c56ab52ba0`。
- 三例使用同一工具定义，SHA-256 为 `537e5234800a1b1dc1d9bc545abda061062bfb82be505648f7be0fec598612a0`。
- 当前 Agent 通过 load_prompt 加载 YAML 指向的模板。每例另记渲染后系统提示哈希。调用生产 OpenAIAgentsStreamAdapter.build_sdk_agent 和 input_items，经已锁定的 Agents SDK Converter 转换严格工具定义和消息，禁用并行工具调用。模型固定，输出上限覆盖生产默认值。仅用现有测试流桥接非流式输出，未经过生产 SDK Runner 与 SSE。另有 frontend/e2e/resume 浏览器层，历史 7 请求验收覆盖过网页和持久化，本轮未重跑。

本地检查工作流可使用 `uv tool run --from actionlint-py==1.7.12.25 actionlint .github/workflows/resume-eval.yml`。该检查不访问 GitHub 仓库配置，无法证明线上 Environment 的审批规则已经设置。

## 会话语言回归

网页把界面语言作为首次无法识别时的默认值。同一用户、同一简历的后续请求从最新一次简历 Agent session 的 `metadata_json.conversation_locale` 恢复中英文偏好。确认、拒绝、工具输出和回放都沿用原运行语言。正文默认保留被编辑段落的语言，用户可明确要求翻译。面试报告使用面试会话的语言。

- `test_replay_real_outputs` 固定重放旧模型输出，仍应检出原有的英文拒绝错误。不要更新样本来消除失败。
- `test_wire` 拦截全部五次请求，检查两次中文、三次英文的系统指令和拒绝后发给模型的英文工具结果。`test_chinese_conversation_english_resume` 以中文要求和理由确认英文改写，检查另一条经历不变。
- 使用 `cd frontend && npm run e2e:resume` 运行隔离浏览器测试。新增场景在中文界面发送英文指令，刷新后拒绝提案，核对英文续写、简历未改、再发 OK 仍用英文。模型为本机模拟服务。
- 真实复测继续使用上文的私有命令，保留完整三例和专用 Token Pass 限制。仅英文提案与拒绝续写历史共 6,058 tokens，需两次请求。完整验收正常五次，历史共 16,061 tokens，语言提示变更后用量可能增加。仍按单轮最多六次、约 45,000 tokens 预留。离线测试无法证明真实模型会遵守更新后的提示。

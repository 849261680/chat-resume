# Vercel AI Gateway 接入与验收

## 启用前

默认配置不变。只在 FastAPI 服务端配置。Railway 运行 `backend/Procfile` 中的 Uvicorn 进程，修改变量后要使新进程生效。Vercel 前端和独立云端测试机不共享 Railway 的配置。不要把密钥放在前端项目、`NEXT_PUBLIC_*`、仓库、命令行参数或聊天里。不要开启 SDK 调试日志。

1. 在隔离环境确认数据处理和费用授权。先在 [模型目录](https://vercel.com/ai-gateway/models) 或公开的 `GET https://ai-gateway.vercel.sh/v1/models` 核对精确的 `provider/model`，再确认工具、流式、JSON、视觉以及上下文长度支持。目录存在不代表套餐覆盖。没有同等能力的模型就暂停迁移。
2. **只用 Token Pass 时**，先核对[当前套餐和入选模型](https://vercel.com/docs/ai-gateway/token-pass)。已有套餐的团队在创建 key 时勾选 Advanced Configuration → Restrict to Token Pass only。专用 key 对不支持的模型或月额度耗尽返回 403，5 美元档窗口用尽返回 429。20 美元档和 5 美元档的规则可能更新。普通 key 或 OIDC 可能自动消耗团队 Gateway 余额，应用无法从字符串判断 key 权限。不要为了排错换成普通 key。BYOK 是另一项独立配置，也可能启用付费回退。
3. 首次真实探测需另行授权。最少只需一个专用测试 key、一个已确认的模型 ID 和出站 HTTPS `ai-gateway.vercel.sh:443`。建议已有套餐内新增现金预算 0 美元，先做一次合成短输入、输出上限 32 tokens 的非工具请求，确认用量后再决定是否试完整 Agent。无套餐或无可用模型就停留在本地夹具。普通 Gateway 的预算是软限制，不能保证零超支。

## 服务端配置

在安全变量管理页填写下列值。示例留空，密钥或模型缺失时请求会失败。单独添加密钥不会切换路由。

```dotenv
OPENAI_AGENTS_PROVIDER=gateway
AI_GATEWAY_API_KEY=
AI_GATEWAY_MODEL=
AI_GATEWAY_RESUME_PARSER_MODEL=
AI_GATEWAY_CHAT_MODEL=
AI_GATEWAY_VISION_MODEL=
```

| 变量 | 用途 |
| --- | --- |
| AI_GATEWAY_MODEL | 必填。简历 Agent、共用 Agent 的 eval，需支持 SSE、工具和用量 |
| AI_GATEWAY_RESUME_PARSER_MODEL | 上传解析，要求 JSON object |
| AI_GATEWAY_CHAT_MODEL | 语义评审、LLM judge、面试报告等 ChatService 请求 |
| AI_GATEWAY_VISION_MODEL | JD 图片识别，要求支持图像输入 |

后三项为空时使用主模型。切换前逐项核对并按需明确设置，原 provider 的模型名称不会自动映射。模型温度、输出上限、工具确认和用户权益逻辑沿用原路径。语音实时服务和外部评测平台不在此开关内。当前主流程没有 LangChain 或 embedding 调用。旧 pi-agent OpenRouter 适配器未接入当前简历运行时。

[认证](https://vercel.com/docs/ai-gateway/authentication-and-byok) 使用 Bearer，固定调用 [POST /v1/chat/completions](https://vercel.com/docs/ai-gateway/sdks-and-apis/openai-chat-completions/chat-completions)。会忽略旧解析 provider、OpenRouter 视觉候选和调用方传入的地址、模型及凭据。Gateway 模式关闭 HTTP 重试和 OpenAI trace，不配置备用模型，不向其他服务商补发。工具多轮仍可产生多次请求。解析失败可降级到本地提取，评分可降级到本地规则。请核对实际解析方式与用量，不能仅凭上传成功或配置状态判断连通性。

## 迁移与回滚

先保存现有配置版本，在隔离后端用合成简历验证，再经授权将模型和 key 一起配置到 Railway 后端，最后切换 provider。观察 `ai_usage` 的 provider、model、feature、HTTP 状态与 tokens。需要估价时按 `gateway/<provider>/<model>` 配置 `AI_PRICING_JSON`，未定价不能当成免费。实际账单以 [Gateway](https://vercel.com/docs/ai-gateway) 为准。

回滚时先暂停新请求，确认原提供商的费用授权，恢复旧 provider 和配套变量并重启，核对路由后移除、撤销测试 key。无需迁移数据库或改前端。回退到不认识 gateway 的旧代码前必须先恢复变量，防止旧版本将未知 provider 解释为 OpenAI。

## 离线复现

使用无真实凭据、无生产 .env 的独立工作区，Python 3.11、uv、Node 24 和 Playwright Chromium。按仓库说明准备依赖。

```bash
cd backend
uv run --no-sync python -m pytest tests/test_gateway.py -q
uv run --no-sync python -m pytest tests -q
uv run --no-sync basedpyright
cd ../frontend
npm ci
npm test
npm run type-check
NEXT_PUBLIC_API_URL=http://127.0.0.1:18080 npm run build
RESUME_E2E_GATEWAY=1 bash e2e/resume/run.sh
```

夹具只在测试进程中改写网关常量，使用随机回环端口、临时 SQLite、模拟邮件和合成资料。断言路径、假 Bearer、模型、JSON 格式、工具与流末用量。Chromium 访问本机 13000，真实 FastAPI 监听 18080。省略 `RESUME_E2E_GATEWAY` 可复测原 DeepSeek 夹具。测试结果不证明真实模型能力、套餐权限、延迟或结算。

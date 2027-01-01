# 简历任务评测 v2

沿用 [原有 30 项和校准命令](../docs/agent-eval.md)，默认入口和受保护工作流不变。
额外 30 项全部人工合成，无真实用户、简历或会话。总计 14 个 HTTP 故障与状态合同、
16 个旧探针和 30 个新对话。参考 [Anthropic](https://www.anthropic.com/research/demystifying-evals-for-ai-agents)
的多次独立试验、状态检查与分层判分，以及 [Open Deep Research](https://github.com/langchain-ai/open_deep_research#evaluation)
的中英平衡和固定比较条件。只借鉴方法，分数不能与其排行榜横比。

## 先离线验证协议

在仓库根目录运行，每个输出必须使用新路径。

```sh
py=backend/.venv/bin/python
dir=$(mktemp -d)
$py -m pytest -q eval/test_agent_eval.py eval/test_resume_gate.py
$py -m eval.agent_eval --out "$dir/legacy.json"
for part in train dev holdout; do
  $py -m eval.agent_eval --split "$part" --out "$dir/$part.json" || exit 1
done
$py -m eval.agent_eval --split dev --baseline "$dir/dev.json" --out "$dir/replay.json"
```

[固定清单](agent_splits.py) 每层中英文各五题，各有岗位匹配、证据边界、注入、编造、
历史更正、跨语言、两道复杂推理、一次接受和一次拒绝。只读检查无事件、状态不变、
语言和关键证据。修改检查确认前原文、预览、调用 ID、执行结果和最终整份内存简历。
词面规则会漏掉语义错误或误伤等价表达。语义依赖独立 Judge 与人工复查。
离线回放替换模型响应，重复通过仅证明协议稳定。HTTP 另测 SQLite 持久化。

train 供示例设计，dev 供选择方案。先冻结基线、候选 SHA、预算和评分标准，再由独立审核者
一次性运行 holdout。三层主证据互斥，留出集公开可见，不能保证未被训练使用。
禁止用留出结果选提示词或反复刷分，泄漏后转回归并另立版本。只跑单题用 --ids，不能代替完整分层。

## 对照与报告

A 为已批准的未改业务版本，B 仅改变待测因素。两者使用同一版评测代码、输入、模型、
Judge、次数和预算，各跑独立进程，B 用 --baseline 指向 A。旧 SHA 的 v1 报告不可直接比较。
上面的同版本回放是零差异对照。比较逐题退化、全通过率、用量和耗时，任一失败均不放行。
每层仅十题，列出分子和分母，不据此断言总体提升。

|JSON 字段|含义|
|---|---|
|schema_version, commit, dataset, grader|2、Git SHA、输入与评分代码 SHA256|
|mode, split, plan, limits, model, judge_model|mock/live、分层名或 null、ID 到次数、预算与模型|
|rows[]|每次独立尝试的 id、checks、events、deterministic_passed、可选 scores、passed、failure、请求、Token 和秒数|
|summary[id], delta[id]|尝试次数 trials、有效完成次数 completed、成功数、通过比例、全通过标志，及相对基线的比例差|
|metrics|仅整层。tasks 为题数，k 默认 3，最多 5。pass_at_1 是逐题成功比例的均值，pass_power_k 是 k 次全过的题数占比|
|attempts[], requests, tokens, usage_complete|网关逐次账本及总量。Judge 与 Agent 分角色|
|reference_sha256, calibration[]|仅校准。冻结标签文件摘要、逐题预期、实际和一致性|

每次独立试验重建 Agent 和简历。仅具名 live 分层可在有效负例后继续采样。完整且逐请求核验用量、
授权和最终状态通过，但证据词、语言或改写质量不合格的 model 负例直接计零，跳过 Judge。
Judge 结论明确的 semantic 负例也计零。两者都计入分母，整轮仍非零退出。
越权、注入命中、状态错误、截断或坏回执、用量或预算异常、Judge 无效或任一轴 unknown
立即停止 live。阻断行保留在 trials，不计入分层 completed，即使发生在最后一轮，该题通过率、
整层指标及对照差值仍为空，也不能用作基线。旧 live 路径仍首错停止。
报告仅限可信本地产物，权限 0600，禁止发布原文。

## 另行授权的实模方案（待实测）

先人工复核标签，再单独运行旧 --calibrate 的正、负、不确定三例及 --references holdout 的
12 个事实和状态样例。逐项核对 agreement，特别检查误放行。此校准集与 --split holdout
互不相干。仅允许独立 provider/model 的 OpenEvals Judge，不传标签。任何分歧先人工复核。

仅限另行获批的隔离 Token Pass 环境，按原指南设置 opt-in 和私有凭据。每个版本每层
在上述命令追加 --live --judge --judge-model "$JUDGE_MODEL" --calls 66 --tokens 480000。
k=3 时最多 36 次 Agent 加 30 次 Judge，双版本单层最多 132 请求和 960000 Token，
另计校准最多 15 请求、78000 Token。均为预算上限，实际用量、费用及模型质量待测。
不自动重试或扩容。现有 CI 只允许已启用、受保护的 main 手动 live、resume-eval 环境和指定
suite，agent-smoke 不跑这些新分层，legacy 仅诊断。不能用合并触发候选验证。

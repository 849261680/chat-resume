"""创建 SDK 模型配置，管理本次调用使用的供应商客户端。"""

from __future__ import annotations

import json
from typing import Any

from openai import AsyncOpenAI, DEFAULT_TIMEOUT, DEFAULT_CONNECTION_LIMITS
from app.services.llm import gateway
from app.services.llm.usage import model_client
from agents import ModelSettings, RunConfig, ToolsToFinalOutputResult
from agents.models.openai_provider import OpenAIProvider
from app.infra.config import settings
from app.runtime.contracts import AgentDefinition
from app.runtime.openai_agents_eval import current_openai_agents_trace_config

OPENAI_AGENTS_PROVIDER_OPENAI = "openai"
OPENAI_AGENTS_PROVIDER_DEEPSEEK = "deepseek"
OPENAI_AGENTS_MODEL_PROVIDER_OPENAI = "openai-agents"
OPENAI_AGENTS_RESUME_MAX_TURNS = 40


def normalized_openai_agents_provider() -> str:
    """用于规范化 OpenAI Agents SDK 的模型供应商配置。"""
    provider = settings.OPENAI_AGENTS_PROVIDER.strip().lower()
    if gateway.enabled():
        return "gateway"
    if provider == OPENAI_AGENTS_PROVIDER_DEEPSEEK:
        return OPENAI_AGENTS_PROVIDER_DEEPSEEK
    return OPENAI_AGENTS_PROVIDER_OPENAI


def openai_agents_chat_model_name() -> str:
    """用于返回当前 OpenAI Agents SDK 聊天模型名称。"""
    return gateway.model_id() if gateway.enabled() else settings.OPENAI_AGENTS_MODEL


def provider_api_key(provider: str) -> str | None:
    """Gateway 密钥只在创建 SDK 客户端时读取，避免进入可序列化的循环配置。"""
    if provider == "gateway":
        return None
    if provider == OPENAI_AGENTS_PROVIDER_DEEPSEEK:
        return settings.DEEPSEEK_API_KEY
    return settings.OPENAI_API_KEY


def model_provider_name(provider: str) -> str:
    """保留 OpenAI 默认标识，其他供应商沿用配置名称。"""
    if provider in {"gateway", OPENAI_AGENTS_PROVIDER_DEEPSEEK}:
        return provider
    return OPENAI_AGENTS_MODEL_PROVIDER_OPENAI


def deepseek_extra_body(provider: str) -> dict[str, Any] | None:
    """用于关闭 DeepSeek thinking mode 以避免工具回放缺失 reasoning_content。"""
    if provider != OPENAI_AGENTS_PROVIDER_DEEPSEEK:
        return None
    thinking_type = settings.DEEPSEEK_THINKING_TYPE.strip().lower()
    if thinking_type not in {"enabled", "disabled"}:
        thinking_type = "disabled"
    return {"thinking": {"type": thinking_type}}


def model_settings(agent: AgentDefinition, provider: str) -> ModelSettings:
    """保留各模型的采样配置、工具顺序和用量统计。"""
    defaults = agent.prompt_spec.model_defaults
    return ModelSettings(
        temperature=defaults.get("temperature", 0.3),
        max_tokens=defaults.get("max_tokens", 1500),
        parallel_tool_calls=False,
        include_usage=True,
        extra_body=deepseek_extra_body(provider),
    )


def tool_use_behavior(_context: Any, tool_results: list[Any]) -> ToolsToFinalOutputResult:
    """记忆等终止型工具直接给出最终答复。"""
    for result in tool_results:
        try:
            value = json.loads(result.output)
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict) and value.get("terminate") is True:
            return ToolsToFinalOutputResult(is_final_output=True, final_output=value.get("message") or result.output)
    return ToolsToFinalOutputResult(is_final_output=False, final_output=None)


class ModelProvider:
    """为一次 SDK 运行持有客户端，审批恢复时复用同一配置。"""

    def __init__(self):
        """客户端按需创建，注入测试模型时不连接外部服务。"""
        self.client: AsyncOpenAI | None = None

    def run_config(self, provider: str, name: str, *, injected: bool = False) -> RunConfig:
        """统一设置 SDK tracing 策略。"""
        config = RunConfig(tracing_disabled=True) if injected else self.provider_run_config(provider, name)
        self.apply_eval_trace_config(config)
        return config

    def provider_run_config(self, provider: str, name: str) -> RunConfig:
        """将网关和 DeepSeek 指向 Chat Completions，OpenAI 使用 Responses。"""
        api_key = provider_api_key(provider)
        if provider == "gateway":
            self.client = AsyncOpenAI(
                api_key=gateway.api_key(), base_url=gateway.BASE_URL, max_retries=0,
                http_client=model_client("gateway", name, timeout=DEFAULT_TIMEOUT,
                                         limits=DEFAULT_CONNECTION_LIMITS),
            )
            return RunConfig(
                model=name,
                model_provider=OpenAIProvider(openai_client=self.client, use_responses=False),
                tracing_disabled=True,
            )
        deepseek = provider == OPENAI_AGENTS_PROVIDER_DEEPSEEK
        if not deepseek and not api_key:
            return RunConfig(model=name)
        self.client = AsyncOpenAI(
            api_key=api_key,
            base_url=settings.DEEPSEEK_API_BASE if deepseek else None,
            http_client=model_client(
                "deepseek" if deepseek else "openai", name,
                timeout=DEFAULT_TIMEOUT, limits=DEFAULT_CONNECTION_LIMITS, follow_redirects=True,
            ),
        )
        return RunConfig(
            model=name,
            model_provider=OpenAIProvider(openai_client=self.client, use_responses=not deepseek),
            tracing_disabled=deepseek,
        )

    @staticmethod
    def apply_eval_trace_config(config: RunConfig) -> None:
        """用于把当前 eval trace 配置写入 SDK RunConfig。"""
        trace_config = current_openai_agents_trace_config()
        if trace_config is None:
            config.tracing_disabled = True
            config.trace_include_sensitive_data = False
            return
        config.workflow_name = trace_config.workflow_name
        config.trace_id = trace_config.trace_id
        config.group_id = trace_config.group_id
        config.trace_metadata = dict(trace_config.metadata)
        config.trace_include_sensitive_data = trace_config.trace_include_sensitive_data

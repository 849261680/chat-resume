"""用于构建 Resume Agent SDK 输入和可用工具。"""

from __future__ import annotations

import asyncio
import json
import re
from copy import deepcopy
from typing import Any

from agents import Agent, FunctionTool
from agents.items import TResponseInputItem, ToolApprovalItem
from agents.models.interface import Model
from app.agents.resume.stream_events import tool_call_failed_event
from app.agents.resume.event_publisher import publish_resume_runtime_event
from app.runtime.resume_trace import operation, tool_fields
from app.runtime.openai_agents_tools import (
    compact_tool_arguments, strict_tool_params_schema, tool_input_guardrail, tool_output_guardrail,
)
from app.runtime.openai_agents_adapter import (
    model_settings, normalized_openai_agents_provider, model_provider_name,
    openai_agents_chat_model_name, tool_use_behavior,
)
from app.agents.resume.language import conversation_language, language_prompt
from app.agents.resume.tool_execution import ResumeToolExecutionStage
from app.runtime.contracts import AgentDefinition, RuntimeEventCallback
from app.agents.resume.message_conversion import (
    resume_chat_history_to_messages,
)



def needs_english_retry(tool: str, params: dict[str, Any]) -> bool:
    """检查生成的选项和解释，允许英文句子内引用中文专名。"""
    fields = [params.get("reason")]
    if tool == "ask_user":
        fields = [params.get("question"), params.get("context"), *(params.get("options") or [])]
    return any(re.match(r"^[^A-Za-z一-龥]*[一-龥]", str(value or "")) for value in fields)


class ResumeTurnContextBuilder:
    """为单次运行绑定原生函数工具与简历审批上下文。"""

    def __init__(self, *, tool_stage: ResumeToolExecutionStage):
        """用于保存工具执行阶段协作者。"""
        self.tool_stage = tool_stage
        self.lock = asyncio.Lock()
        self.shared: dict[str, Any] = {}

    def build_agent(
        self,
        *,
        agent: AgentDefinition,
        user_message: str,
        context: dict[str, Any],
        conversation_history: list[dict[str, str]] | None,
        run_id: str,
        confirmation_queue: asyncio.Queue | None,
        event_queue: asyncio.Queue[Any] | None,
        event_callback: RuntimeEventCallback | None,
        executed_tools: list[dict[str, Any]],
        stream_state: dict[str, Any],
        sdk_model: Model | None = None,
    ) -> tuple[Agent[Any], list[TResponseInputItem]]:
        """生成官方 Agent 及可回放的 Responses 输入。"""
        if not context.get("locale"):
            context["locale"] = conversation_language(user_message)
        context["declined_bullets"] = set()
        context["user_message"] = user_message
        context["conversation_history"] = conversation_history or []
        context["confirmed_diff_items"] = stream_state["confirmed_diff_items"]
        tool_profile = self.tool_profile(agent, context)
        context["tool_profile"] = tool_profile
        tools_schema = self.profiled_tool_schemas(agent, tool_profile)
        context["available_tool_names"] = self.tool_names_from_schemas(tools_schema)
        prompt_context = agent.prompt_context_builder(context)
        system_prompt = agent.prompt_spec.render(**prompt_context)
        system_prompt += language_prompt(context["locale"])
        self.shared = dict(
            agent=agent, run_id=run_id, context=context, confirmation_queue=confirmation_queue,
            event_queue=event_queue, event_callback=event_callback, executed_tools=executed_tools,
            stream_state=stream_state,
        )
        provider = normalized_openai_agents_provider()
        name = openai_agents_chat_model_name()
        inputs = resume_chat_history_to_messages((conversation_history or [])[-agent.max_history_messages:])
        inputs.append({"role": "user", "content": user_message})
        tools = [self.build_tool(schema["function"]) for schema in tools_schema]
        stream_state.update(tool_profile=tool_profile, tool_names=context["available_tool_names"],
                            prompt_chars=len(system_prompt), provider=model_provider_name(provider),
                            model=name, locale=context["locale"], message_count=len(inputs), tool_count=len(tools))
        return Agent(
            name="Resume optimizer", instructions=system_prompt, model=sdk_model or name,
            model_settings=model_settings(agent, provider), tools=list(tools),
            tool_use_behavior=tool_use_behavior,
        ), inputs

    async def decide(self, interruption: ToolApprovalItem) -> tuple[bool, str | None]:
        """使用 SDK 的调用标识匹配预览，拒绝缺失标识的审批。"""
        if not interruption.call_id or not interruption.name:
            raise ValueError("Missing SDK tool approval identity")
        with operation("tool.decision") as data:
            data.update(tool_fields(interruption.name, interruption.call_id))
            approved, message = await self.tool_stage.handle_sdk_tool_approval(
                **self.shared, call_id=interruption.call_id, tool_name=interruption.name,
            )
            data["confirmed"] = approved
            return approved, message

    def build_tool(self, function: dict[str, Any]) -> FunctionTool:
        """让预览和执行使用相同的参数与调用 ID。"""
        name = function["name"]
        parameters = function.get("parameters") or {}
        auto = name in self.shared["agent"].auto_execute_tool_names

        def wrong_language(params: dict[str, Any]) -> bool:
            """英文简历对话中的生成文案需要先校正语言。"""
            return self.shared["context"]["locale"] == "en" and needs_english_retry(name, params)

        async def needs_approval(_run: Any, args: dict[str, Any], call_id: str) -> bool:
            """先执行无副作用的检查，决定是否中断 SDK。"""
            params = compact_tool_arguments(args)
            if auto or wrong_language(params):
                return False
            async with self.lock:
                return await self.tool_stage.prepare_sdk_tool_approval(
                    **self.shared, call_id=call_id, tool_name=name, tool_input=params,
                )

        async def invoke(ctx: Any, raw: str) -> str:
            """用 SDK 校验过的参数调用业务工具，串行化简历写入。"""
            params = compact_tool_arguments(json.loads(raw or "{}"))
            self.shared["stream_state"]["tool_call_count"] += 1
            if wrong_language(params):
                return json.dumps({"success": False, "recoverable": True,
                                   "message": "Retry this tool in English. Rewrite question, options, context and reason in English."})
            with operation("tool.execute") as data:
                data.update(tool_fields(name, ctx.tool_call_id))
                result = await self.execute(name, ctx.tool_call_id, params, auto)
                if result.startswith("{") and json.loads(result).get("success") is False:
                    data["success"] = False
                return result

        async def rejected(call_id: str, code: str) -> None:
            """记录被 SDK 拦截的失败调用，不记录原始参数。"""
            await self.failed_call(name, call_id, code)

        return FunctionTool(
            name=name, description=function.get("description", ""),
            params_json_schema=strict_tool_params_schema(parameters),
            on_invoke_tool=invoke, needs_approval=needs_approval, strict_json_schema=True,
            tool_input_guardrails=[tool_input_guardrail(parameters.get("required", []), rejected)],
            tool_output_guardrails=[tool_output_guardrail()],
        )

    async def failed_call(self, name: str, call_id: str, code: str) -> None:
        """将失败尝试反馈给使用相同工具协议的流式和非流式调用方。"""
        result = {"success": False, "error": code, "recoverable": True}
        tools = self.shared["executed_tools"]
        tools.append({"name": name, "success": False, "result": code})
        await publish_resume_runtime_event(
            event_queue=self.shared["event_queue"], event_callback=self.shared["event_callback"],
            event=tool_call_failed_event(call_id=call_id, tool_id=name, tool_display_name=name,
                                         tool_calls=tools.copy(), result=result, display_message=None),
        )

    async def execute(self, name: str, call_id: str, params: dict[str, Any], auto: bool) -> str:
        """自动工具直接运行，写入工具共用本轮锁。"""
        args = dict(self.shared, tool_name=name, call_id=call_id, tool_input=params)
        if auto:
            return await self.tool_stage.execute_tool_result(**args)
        async with self.lock:
            return await self.tool_stage.execute_tool_result(**args)

    @staticmethod
    def tool_profile(agent: AgentDefinition, context: dict[str, Any]) -> str:
        """用于选择当前轮次实际使用的工具 profile。"""
        requested = context.get("tool_profile")
        if isinstance(requested, str) and requested in agent.tool_profiles:
            return requested
        return agent.default_tool_profile

    @staticmethod
    def profiled_tool_schemas(
        agent: AgentDefinition,
        tool_profile: str,
    ) -> list[dict[str, Any]]:
        """用于按工具 profile 过滤暴露给模型的工具 schema。"""
        allowed = agent.tool_profiles.get(tool_profile)
        if allowed is None:
            allowed = agent.tool_profiles.get(agent.default_tool_profile)
        if not allowed:
            return []
        return [
            deepcopy(schema)
            for schema in agent.tools_schema
            if schema.get("function", {}).get("name") in allowed
        ]

    @staticmethod
    def tool_names_from_schemas(schemas: list[dict[str, Any]]) -> list[str]:
        """用于从工具 schema 列表读取工具名。"""
        names: list[str] = []
        for schema in schemas:
            name = schema.get("function", {}).get("name")
            if isinstance(name, str) and name:
                names.append(name)
        return names


__all__ = ["ResumeTurnContextBuilder"]

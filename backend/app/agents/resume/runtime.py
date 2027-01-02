"""由 OpenAI Agents SDK 驱动简历工具循环，向业务层交付文本与审批事件。"""
from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from time import perf_counter
from typing import Any, AsyncIterator
from uuid import uuid4

from agents import Agent, Runner, RunConfig, RunState
from agents.exceptions import ModelBehaviorError
from agents.items import TResponseInputItem
from agents.models.interface import Model
from agents.result import RunResultStreaming
from agents.stream_events import RawResponsesStreamEvent

from app.agents.resume.event_publisher import publish_resume_runtime_event
from app.agents.resume.observability import bind_observability_state, reset_observability_state
from app.agents.resume.run_lifecycle import ResumeRunLifecycle
from app.agents.resume.stream_events import llm_request_event, text_delta_event
from app.agents.resume.tool_execution import ResumeToolExecutionStage
from app.agents.resume.turn_context import ResumeTurnContextBuilder
from app.runtime.contracts import AgentDefinition, RuntimeEventCallback
from app.runtime.openai_agents_adapter import (
    ModelProvider, OPENAI_AGENTS_RESUME_MAX_TURNS, openai_agents_chat_model_name,
)
from app.runtime.tool_confirmation import ToolConfirmationPolicy
from app.types.stream import ResumeStreamEvent

logger = logging.getLogger(__name__)

_UNEXECUTED_MUTATION_RETRY_PROMPT = (
    "上一轮回复声称已经修改简历，但没有发出结构化工具调用。"
    "如果要新增、修改、删除、拆分、精简或优化简历内容，"
    "必须立即调用一个可用的简历工具；不能只用自然语言声称完成。"
)
_UNEXECUTED_MUTATION_FALLBACK = (
    "我还没有通过简历工具完成修改，因此不能声称已完成改动。请明确要修改的具体条目。"
)

_MUTATION_CLAIM_MARKERS = (
    "已新增",
    "已更新",
    "已修改",
    "已删除",
    "已拆分",
    "已精简",
    "已优化",
    "已经新增",
    "已经更新",
    "已经修改",
    "已经删除",
    "已经拆分",
    "已经精简",
    "已经优化",
)
_MUTATION_COMPLETION_WORDS = (
    "已完成",
    "已经完成",
    "完成。",
    "完成，",
    "完成：",
    "优化总结",
    "修改总结",
    "改动总结",
)
_MUTATION_ACTION_WORDS = (
    "新增",
    "更新",
    "修改",
    "删除",
    "拆分",
    "精简",
    "优化",
    "改写",
    "重写",
    "bullet",
    "要点",
)
_CLAIM_PREFIXES = sorted({
    word[:i] for word in (*_MUTATION_CLAIM_MARKERS, *_MUTATION_COMPLETION_WORDS)
    for i in range(1, len(word))
}, key=len, reverse=True)
_PLANNING_TOOL_NAMES = {
    "add_bullet",
    "add_resume_item",
    "hide_section",
    "remove_bullet",
    "remove_resume_item",
    "show_section",
    "update_bullet",
    "update_item_fields",
    "update_overview",
    "update_profile",
    "update_skills",
    "update_summary",
    "upsert_job_application",
}


def unsupported_claim(text: str) -> bool:
    """检查没有工具执行记录时的修改声明。"""
    if any(marker in text for marker in _MUTATION_CLAIM_MARKERS):
        return True
    return any(w in text for w in _MUTATION_COMPLETION_WORDS) and any(w in text for w in _MUTATION_ACTION_WORDS)


class ResumeAgentRuntime:
    """同步与流式入口共用一次 SDK 执行，只有流式入口需要队列。"""

    def __init__(self, sdk_model: Model | None = None, confirmation_policy: ToolConfirmationPolicy | None = None):
        """允许在测试和评测中注入 SDK 模型。"""
        self.sdk_model = sdk_model
        self.tool_stage = ResumeToolExecutionStage(confirmation_policy)
        self.lifecycle = ResumeRunLifecycle(openai_agents_chat_model_name)

    async def run(self, agent: AgentDefinition, user_message: str, context: dict[str, Any],
                  conversation_history=None, event_callback=None) -> dict[str, Any]:
        """直接等待模型与工具执行完成。"""
        return await self._execute(agent, user_message, context, conversation_history, None, None, event_callback)

    async def run_stream(self, agent: AgentDefinition, user_message: str, context: dict[str, Any],
                         conversation_history=None, confirmation_queue=None,
                         event_callback=None) -> AsyncIterator[ResumeStreamEvent]:
        """审批回调和文本共用有序队列，消费端离开时取消模型。"""
        queue: asyncio.Queue[Any] = asyncio.Queue()
        task = asyncio.create_task(self._execute(
            agent, user_message, context, conversation_history, confirmation_queue, queue, event_callback,
        ))
        task.add_done_callback(lambda _: queue.put_nowait(None))
        try:
            while (event := await queue.get()) is not None:
                yield event
            await task
        finally:
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    async def _execute(self, agent: AgentDefinition, user_message: str, context: dict[str, Any],
                       history: list[dict[str, str]] | None, confirmation: asyncio.Queue | None,
                       queue: asyncio.Queue | None, callback: RuntimeEventCallback | None) -> dict[str, Any]:
        """构建本轮上下文并在所有退出路径释放模型连接。"""
        run_id = uuid4().hex
        state = self.lifecycle.new_stream_state()
        tools: list[dict[str, Any]] = []
        turn = ResumeTurnContextBuilder(tool_stage=self.tool_stage)
        sdk, items = turn.build_agent(
            agent=agent, user_message=user_message, context=context, conversation_history=history,
            run_id=run_id, confirmation_queue=confirmation, event_queue=queue,
            event_callback=callback, executed_tools=tools, stream_state=state, sdk_model=self.sdk_model,
        )
        mode = "stream" if queue is not None else "sync"
        provider = ModelProvider()
        token = bind_observability_state(state)
        started = perf_counter()
        error = None
        try:
            self.lifecycle.trace_run_start(agent, run_id, mode, user_message, history)
            await self._start(turn, sdk, items)
            config = provider.run_config(state["provider"], state["model"], injected=self.sdk_model is not None)
            await self._reply(turn, sdk, items, config)
            self.lifecycle.trace_run_completed(agent, run_id, mode, state)
            return {"content": "".join(state["response_parts"]), "tool_calls": tools}
        except BaseException as exc:
            error = type(exc).__name__
            raise
        finally:
            reset_observability_state(token)
            state["llm_total_ms"] = round((perf_counter() - started) * 1000, 2)
            if provider.client is not None:
                await provider.client.close()
            response = self.lifecycle.llm_response_event(agent, state)
            self.lifecycle.trace_llm_response(agent, run_id, response)
            self.lifecycle.log_run_summary(agent=agent, run_id=run_id, mode=mode, state=state,
                                           success=error is None, error_type=error)
            await self._publish(turn, response)

    async def _start(self, turn: ResumeTurnContextBuilder, sdk: Agent[Any], items: list[TResponseInputItem]) -> None:
        """保留现有回调的提示词、工具集合和请求指标。"""
        args = turn.shared
        agent, state = args["agent"], args["stream_state"]
        prompt = str(sdk.instructions)
        self.lifecycle.trace_prompt(agent, args["run_id"], prompt)
        await self._publish(turn, self.lifecycle.prompt_rendered_event(agent, prompt, args["context"]["user_message"]))
        request = llm_request_event(
            agent_name=agent.prompt_spec.name, model=state["model"],
            messages=[{"role": "system", "content": prompt}, *[dict(i) for i in items]],
            params={"temperature": sdk.model_settings.temperature, "max_tokens": sdk.model_settings.max_tokens},
            tool_names=state["tool_names"], tool_profile=state["tool_profile"], prompt_chars=len(prompt),
        )
        self.lifecycle.trace("agent.trace.llm.request", run_id=args["run_id"], model=state["model"],
                             message_count=len(items), tool_count=len(sdk.tools), tool_names=state["tool_names"])
        await self._publish(turn, request)

    async def _reply(self, turn: ResumeTurnContextBuilder, sdk: Agent[Any],
                     items: list[TResponseInputItem], config: RunConfig) -> None:
        """仅在模型虚报已修改简历时追加一次业务纠正，工具轮次全由 SDK 管理。"""
        state = turn.shared["stream_state"]
        result = await self._run_sdk(turn, sdk, items, config)
        text = str(result.final_output or "")
        if not turn.shared["executed_tools"] and unsupported_claim(text):
            state["mutation_claim_retry_count"] = 1
            english = state["locale"] == "en"
            retry = ("No edit was made. Use a resume tool before claiming a change. Respond in English."
                     if english else _UNEXECUTED_MUTATION_RETRY_PROMPT)
            inputs = result.to_input_list()
            inputs.append({"role": "user", "content": retry})
            result = await self._run_sdk(turn, sdk, inputs, config)
            text = str(result.final_output or "")
            if not turn.shared["executed_tools"] and unsupported_claim(text):
                text = ("I haven't edited your resume. Please specify the item to change."
                        if english else _UNEXECUTED_MUTATION_FALLBACK)
        if text and not state.get("streamed"):
            await self._text(turn, text)
        elif state.get("held_text") and text.endswith(state["held_text"]):
            await self._text(turn, state["held_text"])

    async def _run_sdk(self, turn: ResumeTurnContextBuilder, sdk: Agent[Any],
                       items: list[TResponseInputItem], config: RunConfig) -> RunResultStreaming:
        """只在 SDK 返回待审批工具时恢复同一个 RunState。"""
        inputs: list[TResponseInputItem] | RunState[Any] = items
        state = turn.shared["stream_state"]
        state.update(streamed=False, held_text="", suppress_claim=False)
        while True:
            result = Runner.run_streamed(sdk, inputs, run_config=config, max_turns=OPENAI_AGENTS_RESUME_MAX_TURNS)
            try:
                async for event in result.stream_events():
                    await self._on_event(turn, event)
            except ModelBehaviorError:
                result.cancel()
                unknown = state.get("unknown_tool")
                if not unknown:
                    raise
                await turn.failed_call(unknown[0], unknown[1], "unknown_tool")
                await self._text(turn, "Unknown tool." if state["locale"] == "en" else "无法使用该工具。")
                return result
            except BaseException:
                result.cancel()
                raise
            if not result.interruptions:
                break
            inputs = result.to_state()
            for approval in result.interruptions:
                approved, message = await turn.decide(approval)
                if approved:
                    inputs.approve(approval)
                else:
                    inputs.reject(approval, rejection_message=message)
        usage = result.context_wrapper.usage
        totals = state["usage"]
        for key, value in (("input", usage.input_tokens), ("output", usage.output_tokens),
                           ("total_tokens", usage.total_tokens)):
            totals[key] = totals.get(key, 0) + value
        return result

    async def _on_event(self, turn: ResumeTurnContextBuilder, event: Any) -> None:
        """直接消费 SDK 的 Responses 事件，内部审批事件不进入正文。"""
        if not isinstance(event, RawResponsesStreamEvent):
            return
        state = turn.shared["stream_state"]
        data = event.data
        if data.type == "response.created":
            state.update(held_text="", suppress_claim=False, commentary=False, streamed=False)
            state["tool_preamble"] = any(item.type == "function_call" for item in data.response.output)
        if data.type == "response.output_item.added":
            await self._on_item(turn, data.item)
            return
        if data.type != "response.output_text.delta" or not data.delta:
            return
        if state.get("tool_preamble") or state.get("commentary"):
            return
        if state.get("suppress_claim"):
            return
        text = state.pop("held_text", "") + data.delta
        if not turn.shared["executed_tools"] and unsupported_claim(text):
            state["suppress_claim"] = True
            return
        if not turn.shared["executed_tools"]:
            suffix = next((p for p in _CLAIM_PREFIXES if text.endswith(p)), "")
            state["held_text"] = suffix
            text = text.removesuffix(suffix)
        if text:
            await self._text(turn, text)

    async def _on_item(self, turn: ResumeTurnContextBuilder, item: Any) -> None:
        """只在工具真正开始且尚无正文时展示一次修改计划。"""
        state = turn.shared["stream_state"]
        if item.type == "message":
            state["commentary"] = getattr(item, "phase", None) == "commentary"
        if item.type == "function_call":
            self.lifecycle.trace("agent.trace.reasoning.tool_call_detected", run_id=turn.shared["run_id"],
                                 tool_name=item.name, call_id=item.call_id)
            if item.name and item.name not in state["tool_names"]:
                state["unknown_tool"] = (item.name, item.call_id)
        if item.type == "function_call" and item.name in _PLANNING_TOOL_NAMES:
            if not state["response_parts"] and not state.get("planning_chunk_count"):
                state["planning_chunk_count"] = 1
                plan = ("I'll prepare the requested edit for your review.\n" if state["locale"] == "en"
                        else "我会根据你的要求准备修改建议，供你确认。\n")
                await self._publish(turn, text_delta_event(content=plan))

    async def _text(self, turn: ResumeTurnContextBuilder, text: str) -> None:
        """保留首字和最终正文统计，每个文本片段只发布一次。"""
        state = turn.shared["stream_state"]
        if state["first_token_latency_ms"] is None:
            state["first_token_latency_ms"] = round((perf_counter() - state["started_at"]) * 1000, 2)
            logger.info("resume_agent.model.first_text run=%s model_wait_ms=%.2f",
                        turn.shared["run_id"], state["first_token_latency_ms"])
        self.lifecycle.trace_chunk("agent.trace.intermediate.chunk", run_id=turn.shared["run_id"],
                                   chunk_index=state["chunk_index"] + 1, content_chars=len(text))
        state["streamed"] = True
        state["response_parts"].append(text)
        state["chunk_index"] += 1
        await self._publish(turn, text_delta_event(content=text))

    async def _publish(self, turn: ResumeTurnContextBuilder, event: ResumeStreamEvent) -> None:
        """向调用者的回调和 SSE 队列发送同一业务事件。"""
        await publish_resume_runtime_event(event_queue=turn.shared["event_queue"],
                                           event_callback=turn.shared["event_callback"], event=event)

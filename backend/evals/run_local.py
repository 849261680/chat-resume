#!/usr/bin/env python
"""用于本地运行 Resume Agent 行为门禁。"""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator

from openai.types.responses import ResponseFunctionToolCall
from openai.types.responses import (
    Response,
    ResponseCompletedEvent,
    ResponseContentPartAddedEvent,
    ResponseContentPartDoneEvent,
    ResponseCreatedEvent,
    ResponseFunctionCallArgumentsDeltaEvent,
    ResponseFunctionCallArgumentsDoneEvent,
    ResponseInProgressEvent,
    ResponseOutputItemAddedEvent,
    ResponseOutputItemDoneEvent,
    ResponseOutputMessage,
    ResponseOutputText,
    ResponseTextDeltaEvent,
    ResponseTextDoneEvent,
)
from agents.items import ModelResponse
from agents.models.interface import Model as OpenAIAgentsModel
from agents.usage import Usage as OpenAIAgentsUsage

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents.resume.agent import ResumeAgent  # noqa: E402
from app.agents.resume.runtime import ResumeAgentRuntime  # noqa: E402



@dataclass
class EvalResult:
    """用于保存单条本地 eval 结果。"""

    id: str
    category: str
    passed: bool
    checks: dict[str, Any] = field(default_factory=dict)
    error: str = ""


class ScriptedModel(OpenAIAgentsModel):
    """在 SDK 模型边界提供确定性输出，工具与审批仍由真实 Runner 处理。"""

    def __init__(self, messages: list[list[Any]]):
        """保存每轮原生输出并记录实际请求。"""
        self.messages = messages
        self.inputs: list[Any] = []
        self.tool_names_seen: list[list[str]] = []
        self.calls = 0

    async def get_response(self, system_instructions, input, model_settings, tools, *args, **kwargs) -> ModelResponse:
        """消费一轮脚本，拒绝未计划的模型调用。"""
        self.inputs.append(input)
        self.tool_names_seen.append([tool.name for tool in tools])
        output = await self.next_output(system_instructions, input, model_settings, tools)
        self.calls += 1
        return ModelResponse(output=output, usage=OpenAIAgentsUsage(input_tokens=1, output_tokens=1, total_tokens=2),
                             response_id=f"resp_eval_{self.calls}")

    async def next_output(self, instructions, items, settings, tools) -> list[Any]:
        """允许隔离的网关评测使用相同的 SDK 模型接口。"""
        return self.messages[self.calls]

    async def stream_response(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        """用于生成 SDK streaming events。"""
        model_response = await self.get_response(*args, **kwargs)
        response = Response(
            id=model_response.response_id or "resp_eval",
            created_at=0,
            model="eval-model",
            object="response",
            output=model_response.output,
            parallel_tool_calls=False,
            tool_choice="auto",
            tools=[],
        )
        sequence_number = 0
        yield ResponseCreatedEvent(type="response.created", response=response, sequence_number=sequence_number)
        sequence_number += 1
        yield ResponseInProgressEvent(type="response.in_progress", response=response, sequence_number=sequence_number)
        sequence_number += 1
        for output_index, output_item in enumerate(model_response.output):
            yield ResponseOutputItemAddedEvent(
                type="response.output_item.added",
                item=output_item,
                output_index=output_index,
                sequence_number=sequence_number,
            )
            sequence_number += 1
            if isinstance(output_item, ResponseFunctionToolCall):
                yield ResponseFunctionCallArgumentsDeltaEvent(
                    type="response.function_call_arguments.delta",
                    item_id=output_item.call_id,
                    output_index=output_index,
                    delta=output_item.arguments,
                    sequence_number=sequence_number,
                )
                sequence_number += 1
                yield ResponseFunctionCallArgumentsDoneEvent(
                    type="response.function_call_arguments.done",
                    item_id=output_item.call_id,
                    output_index=output_index,
                    arguments=output_item.arguments,
                    name=output_item.name,
                    sequence_number=sequence_number,
                )
                sequence_number += 1
            if isinstance(output_item, ResponseOutputMessage):
                content = output_item.content[0]
                if isinstance(content, ResponseOutputText):
                    yield ResponseContentPartAddedEvent(
                        type="response.content_part.added",
                        content_index=0,
                        item_id=output_item.id,
                        output_index=output_index,
                        part=content,
                        sequence_number=sequence_number,
                    )
                    sequence_number += 1
                    yield ResponseTextDeltaEvent(
                        type="response.output_text.delta",
                        content_index=0,
                        item_id=output_item.id,
                        output_index=output_index,
                        delta=content.text,
                        logprobs=[],
                        sequence_number=sequence_number,
                    )
                    sequence_number += 1
                    yield ResponseTextDoneEvent(
                        type="response.output_text.done",
                        content_index=0,
                        item_id=output_item.id,
                        output_index=output_index,
                        text=content.text,
                        logprobs=[],
                        sequence_number=sequence_number,
                    )
                    sequence_number += 1
                    yield ResponseContentPartDoneEvent(
                        type="response.content_part.done",
                        content_index=0,
                        item_id=output_item.id,
                        output_index=output_index,
                        part=content,
                        sequence_number=sequence_number,
                    )
                    sequence_number += 1
            yield ResponseOutputItemDoneEvent(
                type="response.output_item.done",
                item=output_item,
                output_index=output_index,
                sequence_number=sequence_number,
            )
            sequence_number += 1
        yield ResponseCompletedEvent(
            type="response.completed",
            response=response,
            sequence_number=sequence_number,
        )


def sample_resume() -> dict[str, Any]:
    """用于生成本地 eval 的最小简历。"""
    return {
        "personal_info": {
            "name": "张三",
            "email": "zhangsan@example.com",
            "photo_url": "data:image/jpeg;base64,avatar-payload",
        },
        "summary": {"text": "3 年 Python 后端开发经验"},
        "work_experience": [
            {
                "id": "work_1",
                "company": "某科技公司",
                "position": "后端开发",
                "highlights": [{"id": "hl_1", "text": "维护多个后台服务"}],
            }
        ],
        "projects": [],
    }


def text_message(text: str) -> list[Any]:
    """构造 SDK 文本输出。"""
    return [ResponseOutputMessage(id="msg_eval", role="assistant", status="completed", type="message",
                                  content=[ResponseOutputText(annotations=[], text=text, type="output_text")])]


def tool_message(name: str, call_id: str, args: dict[str, Any]) -> list[Any]:
    """构造 SDK 函数调用输出。"""
    return [ResponseFunctionToolCall(call_id=call_id, name=name, type="function_call",
                                     arguments=json.dumps(args, ensure_ascii=False))]


class GuardrailRejectModel(ScriptedModel):
    """首轮输出损坏的 JSON，第二轮返回文本。"""

    def __init__(self):
        """避免在测试中调用外部模型。"""
        super().__init__([[ResponseFunctionToolCall(call_id="invalid", name="update_bullet",
                                                    arguments="{bad-json", type="function_call")],
                          text_message("工具参数已被拦截。")])


async def eval_avatar_not_in_prompt() -> EvalResult:
    """用于验证头像不会进入 Agent prompt。"""
    agent = ResumeAgent()
    prompt_context = agent.definition.prompt_context_builder({"resume_content": sample_resume()})
    resume_json = prompt_context["resume_json"]
    checks = {
        "contains_name": "张三" in resume_json,
        "contains_photo_url": "photo_url" in resume_json,
        "contains_data_image": "data:image" in resume_json,
    }
    return EvalResult(
        id="avatar_not_in_prompt",
        category="prompt_context",
        passed=checks["contains_name"] and not checks["contains_photo_url"] and not checks["contains_data_image"],
        checks=checks,
    )


async def eval_reject_diff_keeps_resume_unchanged() -> EvalResult:
    """用于验证用户拒绝 diff 后不修改简历。"""
    agent = ResumeAgent()
    agent.runtime = ResumeAgentRuntime(sdk_model=ScriptedModel([
        tool_message(
            "update_bullet",
            "call_eval_reject",
            {
                "section": "work_experience",
                "item_id": "work_1",
                "bullet_id": "hl_1",
                "text": "优化后台服务维护流程，支撑交付效率提升",
            },
        ),
        text_message("已取消这处修改。"),
    ]))
    resume = sample_resume()
    confirmation_queue: asyncio.Queue[Any] = asyncio.Queue()
    confirmation_queue.put_nowait(False)
    events = []
    async for event in agent.optimize_stream(
        user_message="把第一条工作经历改成优化后台服务维护流程，支撑交付效率提升",
        resume_content=resume,
        conversation_history=[],
        confirmation_queue=confirmation_queue,
    ):
        events.append(event)
    checks = {
        "saw_tool_rejected": any(event.get("tool_rejected") for event in events),
        "original_text_kept": resume["work_experience"][0]["highlights"][0]["text"] == "维护多个后台服务",
    }
    return EvalResult(
        id="reject_diff_keeps_resume_unchanged",
        category="approval",
        passed=all(checks.values()),
        checks=checks,
    )


async def eval_invalid_tool_json_guardrail() -> EvalResult:
    """用于验证 SDK guardrail 会拦截非法工具 JSON。"""
    model = GuardrailRejectModel()
    agent = ResumeAgent(sdk_model=model)
    result = await agent.optimize("优化项目 bullet", sample_resume())
    checks = {
        "guardrail_rejected": model.calls == 2 and "invalid_arguments_json" in str(model.inputs[1]),
        "business_tool_not_executed": all(not call["success"] for call in result["tool_calls"]),
    }
    return EvalResult(
        id="invalid_tool_json_guardrail",
        category="guardrail",
        passed=all(checks.values()),
        checks=checks,
    )

async def run_cases() -> list[EvalResult]:
    """用于执行所有本地 eval case。"""
    cases = [
        eval_avatar_not_in_prompt,
        eval_reject_diff_keeps_resume_unchanged,
        eval_invalid_tool_json_guardrail,
    ]
    results = []
    for case in cases:
        try:
            results.append(await case())
        except Exception as exc:
            results.append(EvalResult(id=case.__name__, category="error", passed=False, error=str(exc)))
    return results


def write_report(results: list[EvalResult]) -> Path:
    """用于写入最新 eval 结果。"""
    result_path = BACKEND_DIR / "evals" / "results" / "latest.json"
    result_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total": len(results),
        "passed": sum(1 for item in results if item.passed),
        "failed": sum(1 for item in results if not item.passed),
        "results": [item.__dict__ for item in results],
    }
    result_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return result_path


async def main() -> int:
    """用于执行本地 eval gate 并返回进程退出码。"""
    results = await run_cases()
    report_path = write_report(results)
    for item in results:
        status = "PASS" if item.passed else "FAIL"
        print(f"{status} {item.id}")
        if item.error:
            print(f"  error={item.error}")
    failed = [item for item in results if not item.passed]
    print(f"wrote {report_path}")
    print(f"passed={len(results) - len(failed)}/{len(results)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

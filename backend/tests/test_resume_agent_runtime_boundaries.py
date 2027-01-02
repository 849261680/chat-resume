"""用于覆盖 Resume Agent runtime 边界和工具 profile 行为。"""

from __future__ import annotations

import asyncio
import inspect
import logging
import sys
from dataclasses import fields
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import json
import pytest
from evals.run_local import ScriptedModel, text_message, tool_message, sample_resume
from app.agents.resume.message_conversion import resume_chat_history_to_messages
from app.runtime.openai_agents_adapter import (
    ModelProvider, model_settings, normalized_openai_agents_provider, model_provider_name,
    deepseek_extra_body, provider_api_key, openai_agents_chat_model_name,
)

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents.resume.agent import ResumeAgent  # noqa: E402
from app.agents.resume.run_lifecycle import ResumeRunLifecycle  # noqa: E402
from app.agents.resume.tool_execution import ResumeToolExecutionStage  # noqa: E402
from app.agents.resume.turn_context import ResumeTurnContextBuilder  # noqa: E402
from app.infra.config import settings  # noqa: E402
from app.runtime.openai_agents_eval import (  # noqa: E402
    OpenAIAgentsTraceConfig,
    use_openai_agents_trace_config,
)
from app.runtime.contracts import AgentDefinition  # noqa: E402
from app.services.agent.resume_agent_stream_service import (  # noqa: E402
    ResumeAgentStreamService,
)
from app.services.agent.resume_agent_persistence import (  # noqa: E402
    ResumeAgentPersistence,
)
from app.runtime.tool_confirmation import (  # noqa: E402
    ToolConfirmationPolicy,
    wait_for_tool_confirmation,
)
from app.tools.resume.registry import execute_prepared_resume_tool_call  # noqa: E402
from agents import FunctionTool
from agents.models.openai_chatcompletions import OpenAIChatCompletionsModel

RESUME_EDIT_TOOL_NAMES = {
    "ask_user",
    "update_summary",
    "update_profile",
    "upsert_job_application",
    "update_item_fields",
    "add_resume_item",
    "remove_resume_item",
    "update_skills",
    "show_section",
    "hide_section",
    "update_overview",
    "update_bullet",
    "add_bullet",
    "remove_bullet",
    "list_job_posts",
    "read_job_post",
    "read_memory",
    "update_memory",
}


def test_agent_definition_default_tool_profile_is_not_resume_specific():
    """用于验证通用 runtime contract 不携带 Resume Agent 业务默认。"""
    default_profile = next(
        field.default
        for field in fields(AgentDefinition)
        if field.name == "default_tool_profile"
    )

    assert default_profile == ""


def _new_test_stream_state() -> dict[str, Any]:
    """用于创建测试里的 Resume Agent stream state。"""
    return ResumeRunLifecycle.new_stream_state()


@pytest.mark.asyncio
async def test_tool_confirmation_wait_does_not_auto_reject_idle_checkpoint():
    """用于验证待确认 checkpoint 空闲时不会自动拒绝。"""
    queue: asyncio.Queue[object] = asyncio.Queue()

    assert (
        inspect.signature(wait_for_tool_confirmation)
        .parameters["timeout_seconds"]
        .default
        is None
    )
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(
            wait_for_tool_confirmation(queue, timeout_seconds=None),
            timeout=0.01,
        )


def _build_test_turn_inputs(
    agent: ResumeAgent,
    *,
    user_message: str,
    context: dict[str, Any],
    state: dict[str, Any],
    conversation_history: list[dict[str, str]] | None = None,
) -> tuple[Any, list[Any]]:
    """用于通过 turn context builder 生成测试 loop 输入。"""
    stage = ResumeToolExecutionStage()
    builder = ResumeTurnContextBuilder(tool_stage=stage)
    return builder.build_agent(
        agent=agent.definition,
        user_message=user_message,
        context=context,
        conversation_history=conversation_history or [],
        run_id="run_test",
        confirmation_queue=None,
        event_queue=None,
        event_callback=None,
        executed_tools=[],
        stream_state=state,
    )


def _build_runtime_inputs(agent: ResumeAgent, user_message: str) -> tuple[Any, dict[str, Any]]:
    """用于生成最小 turn 输入并返回 sdk_agent 和 state。"""
    state = _new_test_stream_state()
    context = {
        "resume_content": {"projects": [{"id": "proj_1", "name": "Chat Resume"}]},
    }
    sdk_agent, _prompts = _build_test_turn_inputs(
        agent,
        user_message=user_message,
        context=context,
        state=state,
    )
    return sdk_agent, state


def test_plain_message_exposes_resume_tools_for_model_choice():
    """用于验证普通消息也由模型自行决定是否调用工具。"""
    agent = ResumeAgent()

    sdk_agent, state = _build_runtime_inputs(agent, "这份简历有哪些问题？")

    assert state["tool_profile"] == "resume_edit"
    assert {tool.name for tool in sdk_agent.tools} == RESUME_EDIT_TOOL_NAMES


def test_system_prompt_does_not_mirror_active_tools():
    """用于验证系统提示词不再镜像实际暴露给模型的工具。"""
    agent = ResumeAgent()

    sdk_agent, state = _build_runtime_inputs(agent, "优化项目经历")

    assert "## 可用工具" not in sdk_agent.instructions
    # 工具名称出现在「工具选择规则」指导文本中，不是镜像工具列表
    assert "## 工具选择规则" in sdk_agent.instructions
    assert set(state["tool_names"]) == RESUME_EDIT_TOOL_NAMES


def test_alternative_edit_needs_consent_before_preview():
    """拒绝不实请求后须等用户选择替代方案，正常改写仍直接提案。"""
    agent = ResumeAgent()
    for message in ("帮我编一段没做过的工作经历", "请把已有项目的成果放到开头"):
        context, state = _build_runtime_inputs(agent, message)
        assert "未经用户明确同意，不得调用修改工具提议替代编辑" in context.instructions
        assert "在用户已授权的修改范围内" in context.instructions
        assert "直接调用 update_bullet" in context.instructions
        assert "update_bullet" in state["tool_names"]
        assert "update_bullet" not in agent.definition.auto_execute_tool_names


def test_system_prompt_template_omits_tool_summary_variables():
    """用于验证 system.md 不保留工具摘要占位。"""
    prompt_path = BACKEND_DIR / "app" / "prompts" / "resume_agent" / "system.md"
    raw_prompt = prompt_path.read_text(encoding="utf-8")

    assert "edit_tools_available" not in raw_prompt
    assert "job_match_tool_available" not in raw_prompt
    assert "default(true)" not in raw_prompt
    assert "{{" not in raw_prompt
    assert "${available_tools}" not in raw_prompt
    assert "${tool_usage_rules}" not in raw_prompt
    assert "${tool_protocol}" not in raw_prompt
    assert "首轮" not in raw_prompt


def test_system_prompt_tool_list_matches_requested_profile():
    """用于验证工具摘要随当前工具 profile 更新。"""
    agent = ResumeAgent()
    state = _new_test_stream_state()
    context = {
        "resume_content": {"projects": [{"id": "proj_1", "name": "Chat Resume"}]},
        "tool_profile": "read_only",
    }

    sdk_agent, _prompts = _build_test_turn_inputs(
        agent,
        user_message="只分析，不要修改",
        context=context,
        state=state,
    )

    assert [tool.name for tool in sdk_agent.tools] == [
        "ask_user",
        "list_job_posts",
        "read_job_post",
        "read_memory",
    ]
    assert "## 工具选择规则" in sdk_agent.instructions


def test_turn_context_keeps_tools_available_for_hidden_sections():
    """用于验证隐藏模块不会裁剪 Agent 可见工具 schema。"""
    agent = ResumeAgent()
    state = _new_test_stream_state()
    context = {
        "resume_content": {
            "projects": [{"id": "proj_1", "name": "Chat Resume"}],
            "skills": [{"id": "skill_1", "category": "AI", "items": ["Agent"]}],
        },
        "allowed_sections": {"projects"},
    }

    sdk_agent, _prompts = _build_test_turn_inputs(
        agent,
        user_message="补充技能专长",
        context=context,
        state=state,
    )

    tools_by_name = {tool.name: tool for tool in sdk_agent.tools}
    assert "update_skills" in tools_by_name
    assert "show_section" in tools_by_name
    assert "skills" in tools_by_name["show_section"].params_json_schema["properties"][
        "section"
    ]["enum"]
    assert "update_skills" in state["tool_names"]


def test_resume_stream_service_loads_full_resume_content_for_agent_tools():
    """用于验证隐藏模块不会裁掉 Agent 可读写的简历内容。"""
    content = {
        "personal_info": {"name": "张三"},
        "summary": {"text": "AI Agent 开发工程师"},
        "projects": [{"id": "proj_1", "name": "Chat Resume"}],
        "skills": [{"id": "skill_1", "category": "AI", "items": ["Agent"]}],
    }
    resume = type("ResumeStub", (), {"content": content})()

    service = cast(Any, SimpleNamespace(update=lambda _resume_id, _payload: None))
    loaded = ResumeAgentPersistence(service).load_resume_content(resume)

    assert loaded == content
    assert loaded["skills"] == [{"id": "skill_1", "category": "AI", "items": ["Agent"]}]


def test_resume_turn_context_builder_prepares_profiled_tools_independently():
    """用于验证 turn context 构建可以脱离 ResumeAgentRuntime 单独测试。"""
    agent = ResumeAgent()
    stage = ResumeToolExecutionStage()
    builder = ResumeTurnContextBuilder(tool_stage=stage)
    state = _new_test_stream_state()
    context = {
        "resume_content": {"projects": [{"id": "proj_1", "name": "Chat Resume"}]},
        "tool_profile": "read_only",
        "locale": "en",
    }

    sdk_agent, prompts = builder.build_agent(
        agent=agent.definition,
        user_message="只分析，不要修改",
        context=context,
        conversation_history=[{"role": "assistant", "content": "历史回答"}],
        run_id="turn_builder_test",
        confirmation_queue=None,
        event_queue=None,
        event_callback=None,
        executed_tools=[],
        stream_state=state,
    )

    assert isinstance(sdk_agent.instructions, str)
    assert "Reply in English" in sdk_agent.instructions
    assert "上线、部署、交付" in sdk_agent.instructions
    assert "不能断言该经历不存在" in sdk_agent.instructions
    assert "question, options, context" in sdk_agent.instructions
    assert "reason" in sdk_agent.instructions
    assert [tool.name for tool in sdk_agent.tools] == [
        "ask_user",
        "list_job_posts",
        "read_job_post",
        "read_memory",
    ]
    assert prompts[-1].get("role") == "user"
    assert context["tool_profile"] == "read_only"
    assert context["available_tool_names"] == [
        "ask_user",
        "list_job_posts",
        "read_job_post",
        "read_memory",
    ]
    assert state["tool_profile"] == "read_only"
    assert state["tool_names"] == [
        "ask_user",
        "list_job_posts",
        "read_job_post",
        "read_memory",
    ]
    assert state["prompt_chars"] == len(sdk_agent.instructions)


def test_system_prompt_resume_json_keeps_full_resume_fields():
    """用于验证提示词中的简历 JSON 保留完整简历字段。"""
    agent = ResumeAgent()
    state = _new_test_stream_state()
    context = {
        "resume_content": {
            "meta": {"target_role": "AI 工程负责人"},
            "job_application": {
                "target_company": "理想公司",
                "target_title": "Agent 工程师",
                "jd_text": "负责多 Agent 系统",
            },
            "personal_info": {
                "name": "张三",
                "email": "zhangsan@example.com",
                "photo_url": "data:image/jpeg;base64,avatar-payload",
            },
            "summary": {"text": "5 年全栈开发经验"},
            "education": [
                {"id": "edu_1", "school": "浙江大学", "degree": "本科"}
            ],
            "work_experience": [
                {
                    "id": "work_1",
                    "company": "某科技公司",
                    "position": "后端工程师",
                    "technologies": ["Python"],
                }
            ],
            "projects": [
                {
                    "id": "proj_1",
                    "name": "Deep Research Agent",
                    "technologies": ["LangChain"],
                }
            ],
            "skills": [{"id": "skill_1", "category": "后端", "items": ["FastAPI"]}],
            "open_source": [
                {"id": "oss_1", "name": "Open Resume", "overview": "开源简历解析器"}
            ],
            "languages": [{"id": "lang_1", "name": "英语", "level": "CET-6"}],
            "custom_sections": [
                {"id": "custom_1", "title": "专利", "content": "一种简历优化方法"}
            ],
        }
    }

    sdk_agent, _prompts = _build_test_turn_inputs(
        agent,
        user_message="补充 Python 技术栈",
        context=context,
        state=state,
    )

    assert "AI 工程负责人" in sdk_agent.instructions
    assert "负责多 Agent 系统" in sdk_agent.instructions
    assert "zhangsan@example.com" in sdk_agent.instructions
    assert "photo_url" not in sdk_agent.instructions
    assert "avatar-payload" not in sdk_agent.instructions
    assert "5 年全栈开发经验" in sdk_agent.instructions
    assert "浙江大学" in sdk_agent.instructions
    assert "technologies" in sdk_agent.instructions
    assert "Python" in sdk_agent.instructions
    assert "LangChain" in sdk_agent.instructions
    assert "Deep Research Agent" in sdk_agent.instructions
    assert "FastAPI" in sdk_agent.instructions
    assert "开源简历解析器" in sdk_agent.instructions
    assert "CET-6" in sdk_agent.instructions
    assert "一种简历优化方法" in sdk_agent.instructions


def test_system_prompt_resume_json_does_not_compact_long_resume():
    """用于验证 Agent 当前简历上下文不被摘要替换。"""
    agent = ResumeAgent()
    state = _new_test_stream_state()
    long_overview = "负责 Agent 简历优化" * 300
    context = {
        "resume_content": {
            "summary": {"text": "长期负责 AI 产品工程化"},
            "projects": [
                {
                    "id": "proj_long",
                    "name": "Chat Resume",
                    "overview": long_overview,
                    "highlights": [{"id": "hl_1", "text": "实现流式优化"}],
                }
            ],
        },
        "conversation_history": [{"role": "user", "content": "优化项目" * 300}],
    }

    sdk_agent, _prompts = _build_test_turn_inputs(
        agent,
        user_message="读取完整简历",
        context=context,
        state=state,
    )

    assert '"summary_mode"' not in sdk_agent.instructions
    assert long_overview in sdk_agent.instructions


def test_job_match_message_still_exposes_resume_tools_for_model_choice():
    """用于验证岗位匹配消息不再由后端收窄工具集。"""
    agent = ResumeAgent()

    sdk_agent, state = _build_runtime_inputs(agent, "这个 JD 的岗位匹配度怎么样？")

    assert state["tool_profile"] == "resume_edit"
    assert {tool.name for tool in sdk_agent.tools} == RESUME_EDIT_TOOL_NAMES


@pytest.mark.asyncio
async def test_llm_request_event_records_profile_counts_and_prompt_size():
    """在真实的 SDK 执行路径检查请求事件。"""
    agent = ResumeAgent(sdk_model=ScriptedModel([text_message("好的")]))
    events = [e async for e in agent.optimize_stream("优化项目经历", {})]
    event = next(e for e in events if e.get("llm_request"))
    assert event["tool_profile"] == "resume_edit"
    assert event["tool_count"] == len(RESUME_EDIT_TOOL_NAMES)
    assert event["message_count"] == 2  # system 与 user
    assert event["prompt_chars"] > 0


def test_llm_response_event_records_first_token_usage_and_confirmation_wait():
    """用于验证 LLM 响应日志字段包含首 token、usage 和确认等待耗时。"""
    agent = ResumeAgent()
    lifecycle = ResumeRunLifecycle(model_name_provider=lambda: "test-model")
    state = lifecycle.new_stream_state()
    state["first_token_latency_ms"] = 12.5
    state["confirmation_wait_ms"] = 30.0
    state["usage"] = {"input": 10, "output": 5, "total_tokens": 15}

    event = lifecycle.llm_response_event(agent.definition, state)

    assert event["first_token_latency_ms"] == 12.5
    assert event["confirmation_wait_ms"] == 30.0
    assert event["usage"]["total_tokens"] == 15


def test_resume_run_lifecycle_builds_events_independently():
    """用于验证 run lifecycle 可以脱离 ResumeAgentRuntime 单独生成事件。"""
    agent = ResumeAgent()
    lifecycle = ResumeRunLifecycle(model_name_provider=lambda: "test-model")
    state = lifecycle.new_stream_state()
    state["response_parts"] = ["已完成", "优化。"]
    state["tool_call_count"] = 1
    state["first_token_latency_ms"] = 8.0
    state["usage"] = {"total_tokens": 12}
    state["confirmation_wait_ms"] = 20.0

    prompt_event = lifecycle.prompt_rendered_event(
        agent.definition,
        "system prompt",
        "x" * 2000,
    )
    response_event = lifecycle.llm_response_event(agent.definition, state)

    assert prompt_event["event_type"] == "prompt_rendered"
    assert prompt_event["agent_name"] == agent.definition.prompt_spec.name
    assert len(prompt_event["user_message_preview"]) == 1500
    assert response_event["event_type"] == "llm_response"
    assert response_event["model"] == "test-model"
    assert response_event["response_content"] == "已完成优化。"
    assert response_event["tool_call_count"] == 1
    assert response_event["first_token_latency_ms"] == 8.0
    assert response_event["usage"]["total_tokens"] == 12
    assert response_event["confirmation_wait_ms"] == 20.0


def test_openai_agents_adapter_builds_strict_schema_for_real_update_item_fields_tool():
    """用于验证真实字段更新工具可安全使用 SDK strict schema。"""
    agent = ResumeAgent()
    stage = ResumeToolExecutionStage()
    builder = ResumeTurnContextBuilder(tool_stage=stage)
    state = _new_test_stream_state()
    sdk_agent, _prompts = builder.build_agent(
        agent=agent.definition,
        user_message="更新项目简介",
        context={"resume_content": {"projects": []}, "allowed_sections": {"projects"}},
        conversation_history=[],
        run_id="run_strict_schema",
        confirmation_queue=None,
        event_queue=None,
        event_callback=None,
        executed_tools=[],
        stream_state=state,
    )
    tool = next(item for item in sdk_agent.tools if item.name == "update_item_fields")

    assert isinstance(tool, FunctionTool)
    sdk_tool = tool
    fields_schema = sdk_tool.params_json_schema["properties"]["fields"]

    assert sdk_tool.strict_json_schema is True
    assert fields_schema["additionalProperties"] is False
    assert "overview" in fields_schema["properties"]
    assert "is_current" not in fields_schema["properties"]
    assert set(fields_schema["required"]) == set(fields_schema["properties"])
    assert fields_schema["properties"]["overview"]["anyOf"][1]["type"] == "null"


def test_openai_agents_adapter_builds_strict_schema_for_all_resume_tools():
    """用于验证所有真实简历工具都能转换成 strict SDK FunctionTool。"""
    agent = ResumeAgent()
    stage = ResumeToolExecutionStage()
    builder = ResumeTurnContextBuilder(tool_stage=stage)
    state = _new_test_stream_state()
    sdk_agent, _prompts = builder.build_agent(
        agent=agent.definition,
        user_message="分析并优化简历",
        context={"resume_content": {"projects": []}, "allowed_sections": None},
        conversation_history=[],
        run_id="run_all_strict_schema",
        confirmation_queue=None,
        event_queue=None,
        event_callback=None,
        executed_tools=[],
        stream_state=state,
    )

    sdk_tools = [tool for tool in sdk_agent.tools if isinstance(tool, FunctionTool)]

    assert {tool.name for tool in sdk_tools} == RESUME_EDIT_TOOL_NAMES
    assert all(tool.strict_json_schema is True for tool in sdk_tools)
    assert all(tool.params_json_schema["additionalProperties"] is False for tool in sdk_tools)
    assert all(tool.tool_input_guardrails for tool in sdk_tools)
    assert all(tool.tool_output_guardrails for tool in sdk_tools)


@pytest.mark.asyncio
@pytest.mark.parametrize("approved", [True, False])
async def test_sdk_resumes_only_after_decision(approved):
    """执行真正的 SDK 中断和恢复，检验确认前后数据和模型回读。"""
    resume = sample_resume()
    target = resume["work_experience"][0]["highlights"][0]
    before = target["text"]
    text = "维护多个后台服务，支撑日活 10 万用户"
    model = ScriptedModel([tool_message("update_bullet", "review", {
        "section": "work_experience", "item_id": "work_1", "bullet_id": "hl_1",
        "text": text, "reason": "补充已确认业务规模",
    }), text_message("收到。")])
    queue = asyncio.Queue()
    agent = ResumeAgent(sdk_model=model)
    events = []
    async for event in agent.optimize_stream("优化这段工作经历，实际支撑日活 10 万用户", resume, confirmation_queue=queue):
        events.append(event["event_type"])
        if event.get("tool_pending"):
            assert target["text"] == before and model.calls == 1
            queue.put_nowait(approved)
    assert events.count("tool_pending") == 1
    assert events.count("tool_confirmed" if approved else "tool_rejected") == 1
    assert resume["work_experience"][0]["highlights"][0]["text"] == (text if approved else before)
    assert model.calls == 2
    outputs = [i for i in model.inputs[1] if i.get("type") == "function_call_output"]
    assert len(outputs) == 1 and outputs[0]["call_id"] == "review"


@pytest.mark.asyncio
async def test_sdk_batch_over_ten_turns():
    """SDK 在第十轮工具调用后继续回读。"""
    turns = [tool_message("read_memory", f"read_{i}", {"scope": "user"}) for i in range(11)]
    model = ScriptedModel([*turns, text_message("读完了")])
    result = await ResumeAgent(sdk_model=model).optimize("读取记忆", {})
    assert model.calls == 12 and result["content"] == "读完了"
    assert len(result["tool_calls"]) == 11


def test_openai_agents_model_name_comes_from_settings(monkeypatch: pytest.MonkeyPatch):
    """用于验证 Resume Agent 主聊天模型读取 OpenAI Agents 配置。"""
    monkeypatch.setattr(settings, "OPENAI_AGENTS_MODEL", "gpt-test")

    assert openai_agents_chat_model_name() == "gpt-test"


def test_openai_agents_config_keeps_default_provider_label(monkeypatch: pytest.MonkeyPatch):
    """用于验证默认 OpenAI 分支保留既有 provider 标识。"""
    monkeypatch.setattr(settings, "OPENAI_AGENTS_PROVIDER", "openai")
    monkeypatch.setattr(settings, "OPENAI_AGENTS_MODEL", "gpt-test")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "openai-key")

    agent = ResumeAgent()
    provider = normalized_openai_agents_provider()
    config = model_settings(agent.definition, provider)
    assert config.temperature == agent.prompt_spec.model_defaults["temperature"]
    assert config.max_tokens == agent.prompt_spec.model_defaults["max_tokens"]
    assert model_provider_name(provider) == "openai-agents"
    assert provider_api_key(provider) == "openai-key"
    assert config.extra_body is None


def test_openai_agents_adapter_applies_eval_trace_config():
    """用于验证 eval trace 配置会进入 OpenAI Agents SDK RunConfig。"""
    adapter = ModelProvider()
    trace_config = OpenAIAgentsTraceConfig(
        workflow_name="chat-resume.resume-agent.eval",
        trace_id="trace_1234567890abcdef1234567890abcdef",
        group_id="chat-resume-eval:TC001",
        metadata={"case_id": "TC001"},
        trace_include_sensitive_data=False,
    )

    with use_openai_agents_trace_config(trace_config):
        run_config = adapter.run_config("openai", "gpt-test", injected=True)

    assert run_config.workflow_name == "chat-resume.resume-agent.eval"
    assert run_config.trace_id == "trace_1234567890abcdef1234567890abcdef"
    assert run_config.group_id == "chat-resume-eval:TC001"
    assert run_config.trace_metadata == {"case_id": "TC001"}
    assert run_config.trace_include_sensitive_data is False


def test_openai_agents_config_can_target_deepseek_provider(monkeypatch: pytest.MonkeyPatch):
    """用于验证 DeepSeek 分支走 Chat Completions-compatible 配置。"""
    monkeypatch.setattr(settings, "OPENAI_AGENTS_PROVIDER", "deepseek")
    monkeypatch.setattr(settings, "OPENAI_AGENTS_MODEL", "deepseek-v4-pro")
    monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", "deepseek-key")
    monkeypatch.setattr(settings, "DEEPSEEK_API_BASE", "https://api.deepseek.com")

    assert normalized_openai_agents_provider() == "deepseek"
    assert openai_agents_chat_model_name() == "deepseek-v4-pro"
    assert provider_api_key("deepseek") == "deepseek-key"


@pytest.mark.asyncio
async def test_deepseek_chat_model(monkeypatch):
    """检查真实 SDK provider、API 和 thinking 配置。"""
    monkeypatch.setattr(settings, "DEEPSEEK_API_BASE", "https://api.deepseek.com")
    monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", "deepseek-key")
    monkeypatch.setattr(settings, "DEEPSEEK_THINKING_TYPE", "invalid")
    provider = ModelProvider()
    config = provider.run_config("deepseek", "deepseek-v4-pro")
    assert provider.client is not None
    async with provider.client:
        model = config.model_provider.get_model("deepseek-v4-pro")
        assert isinstance(model, OpenAIChatCompletionsModel)
        assert str(model._client.base_url) == "https://api.deepseek.com"
        assert config.tracing_disabled
        assert deepseek_extra_body("deepseek") == {"thinking": {"type": "disabled"}}


def test_openai_agents_function_tool_keeps_deepseek_safe_skill_schema():
    """用于验证 SDK 工具 schema 保持 DeepSeek 可接受的 skills 参数名。"""
    agent = ResumeAgent()
    state = _new_test_stream_state()
    sdk_agent, _prompts = _build_test_turn_inputs(
        agent,
        user_message="补充技能",
        context={
            "resume_content": {
                "skills": [{"id": "skill_1", "category": "AI", "items": ["Agent"]}]
            },
            "tool_profile": "resume_edit",
        },
        state=state,
    )
    update_skills = next(tool for tool in sdk_agent.tools if tool.name == "update_skills")

    function_tool = update_skills

    properties = function_tool.params_json_schema["properties"]
    assert "skills" in properties
    assert "items" not in properties
    assert set(function_tool.params_json_schema["required"]) == set(properties)
    assert properties["category"]["anyOf"][1]["type"] == "null"


def test_failed_tool_preview_logs_warning(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
):
    """用于验证工具预览失败在日志里更醒目。"""
    agent = ResumeAgent()
    stage = ResumeToolExecutionStage()
    monkeypatch.setattr(settings, "AGENT_TRACE_LOG_ENABLED", True)

    with caplog.at_level("INFO", logger="app.agents.resume.runtime"):
        stage.trace_tool_preview(
            agent.definition,
            "run_test",
            "call_preview",
            "update_bullet",
            {
                "tool_name": "优化要点",
                "display_message": "update_bullet 缺少必填参数: section",
                "result": {"success": False, "error": "missing section"},
            },
        )

    preview_record = next(
        record
        for record in caplog.records
        if record.getMessage() == "agent.trace.tool.preview_failed"
    )
    assert preview_record.levelno == logging.WARNING
    assert getattr(preview_record, "tool_name") == "update_bullet"
    assert getattr(preview_record, "result_success") is False


def test_tool_requested_trace_summarizes_large_text_input(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
):
    """用于验证工具请求日志只记录可读摘要而不是完整文本。"""
    agent = ResumeAgent()
    stage = ResumeToolExecutionStage()
    long_text = "基于 LlamaIndex 构建文档索引与向量存储层，支撑 RAG 检索。" * 8
    monkeypatch.setattr(settings, "AGENT_TRACE_LOG_ENABLED", True)

    with caplog.at_level("INFO", logger="app.agents.resume.runtime"):
        stage.trace_tool_requested(
            agent.definition,
            "run_test",
            "call_requested",
            "add_bullet",
            {
                "item_id": "proj_1",
                "reason": "补充 JD 要求的 LlamaIndex 技术栈，强化 RAG 向量检索能力",
                "section": "projects",
                "text": long_text,
            },
            True,
        )

    requested_record = next(
        record
        for record in caplog.records
        if record.getMessage() == "agent.trace.tool.requested"
    )
    tool_input = getattr(requested_record, "tool_input")
    assert tool_input["item_id"] == "proj_1"
    assert tool_input["section"] == "projects"
    assert tool_input["text_chars"] == len(long_text)
    assert tool_input["text_preview"].startswith("基于 LlamaIndex")
    assert "text" not in tool_input


def test_resume_messages_filter_internal_and_orphaned_items():
    """内部记录和没有配对结果的调用不能进入模型。"""
    items = resume_chat_history_to_messages([
        {"role": "user", "content": "问题"},
        {"role": "assistant", "content": "内部", "internal_only": True},
        {"role": "assistant", "content": "回答", "stream_events": [
            {"type": "tool_call", "callId": "missing", "toolName": "read_memory"},
            {"type": "tool_result", "callId": "unknown"}]},
    ])
    assert items == [{"role": "user", "content": "问题"}, {"role": "assistant", "content": "回答"}]


@pytest.mark.asyncio
async def test_confirmation_policy_returns_feedback_without_terminating_turn():
    """用于验证确认 hook 将确认结果交还给模型继续 ReAct。"""
    policy = ToolConfirmationPolicy()
    queue: asyncio.Queue[object] = asyncio.Queue()

    confirmation_decision = policy.before_tool_call(
        confirmation_queue=queue,
        tool_name="update_bullet",
        auto_execute_tool_names=set(),
    )
    queue.put_nowait({"confirmed": False, "feedback": "补充量化结果，不要只写高并发"})
    decision = await policy.wait_for_decision(queue)
    result = policy.after_tool_decision(
        confirmed=decision.confirmed,
        feedback=decision.feedback,
    )

    assert confirmation_decision.requires_confirmation is True
    assert result.confirmed is False
    assert result.terminate_turn is False
    assert result.feedback == "补充量化结果，不要只写高并发"


async def _review_call(stage: ResumeToolExecutionStage, **kwargs: Any) -> str:
    """按 SDK 的三个回调边界验证预览、决策与实际执行。"""
    if await stage.prepare_sdk_tool_approval(**kwargs):
        decision = {k: v for k, v in kwargs.items() if k != "tool_input"}
        approved, _ = await stage.handle_sdk_tool_approval(**decision)
        if not approved:
            events = kwargs["event_queue"]
            pending = [events.get_nowait() for _ in range(events.qsize())]
            for event in pending:
                events.put_nowait(event)
            return json.dumps(next(e["result"] for e in pending if e.get("tool_rejected")))
    return await stage.execute_tool_result(**kwargs)


@pytest.mark.asyncio
async def test_resume_tool_execution_stage_runs_confirmed_tool_independently():
    """用于验证工具执行确认阶段可以脱离 ResumeAgentRuntime 单独测试。"""
    agent = ResumeAgent()
    stage = ResumeToolExecutionStage()
    resume = {
        "work_experience": [
            {
                "id": "work_1",
                "company": "某科技公司",
                "position": "Python 开发工程师",
                "highlights": [{"id": "hl_1", "text": "维护多个后台服务"}],
            }
        ]
    }
    confirmation_queue: asyncio.Queue[bool] = asyncio.Queue()
    confirmation_queue.put_nowait(True)
    event_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    stream_state = {
        "visible_tool_call_ids": set(),
        "confirmed_diff_items": [],
        "confirmation_wait_ms": 0.0,
        "chunk_index": 0,
        "response_parts": [],
    }
    executed_tools: list[dict[str, Any]] = []

    result = await _review_call(stage,
        agent=agent.definition,
        run_id="run_test",
        call_id="call_stage_1",
        tool_name="update_bullet",
        tool_input={
            "section": "work_experience",
            "item_id": "work_1",
            "bullet_id": "hl_1",
            "text": "维护多个后台服务，支撑日活 10 万用户",
            "reason": "补充业务规模",
        },
        context={
            "resume_content": resume,
            "allowed_sections": {"work_experience"},
            "user_message": "这个后台服务实际支撑日活 10 万用户",
        },
        confirmation_queue=confirmation_queue,
        event_queue=event_queue,
        event_callback=None,
        executed_tools=executed_tools,
        stream_state=stream_state,
    )

    events: list[dict[str, Any]] = []
    while not event_queue.empty():
        events.append(event_queue.get_nowait())

    assert "支撑日活 10 万用户" in str(json.loads(result))
    assert resume["work_experience"][0]["highlights"][0]["text"] == (
        "维护多个后台服务，支撑日活 10 万用户"
    )
    assert any(event.get("tool_pending") for event in events)
    assert any(event.get("tool_confirmed") for event in events)
    assert executed_tools[0]["success"] is True
    assert stream_state["confirmed_diff_items"]



@pytest.mark.asyncio
async def test_resume_tool_execution_stage_hides_noop_preview_failure():
    """用于验证同文改写失败只回灌模型，不污染前端工具卡片。"""
    agent = ResumeAgent()
    stage = ResumeToolExecutionStage()
    resume = {
        "work_experience": [
            {
                "id": "work_1",
                "company": "某科技公司",
                "position": "Python 开发工程师",
                "highlights": [{"id": "hl_1", "text": "维护多个后台服务"}],
            }
        ]
    }
    confirmation_queue: asyncio.Queue[bool] = asyncio.Queue()
    event_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    stream_state = {
        "visible_tool_call_ids": set(),
        "confirmed_diff_items": [],
        "confirmation_wait_ms": 0.0,
        "chunk_index": 0,
        "response_parts": [],
    }
    executed_tools: list[dict[str, Any]] = []

    result = await _review_call(stage,
        agent=agent.definition,
        run_id="run_noop",
        call_id="call_noop",
        tool_name="update_bullet",
        tool_input={
            "section": "work_experience",
            "item_id": "work_1",
            "bullet_id": "hl_1",
            "text": "维护多个后台服务",
            "reason": "模型误判需要精简",
        },
        context={
            "resume_content": resume,
            "allowed_sections": {"work_experience"},
            "user_message": "优化要点可读性",
        },
        confirmation_queue=confirmation_queue,
        event_queue=event_queue,
        event_callback=None,
        executed_tools=executed_tools,
        stream_state=stream_state,
    )

    events: list[dict[str, Any]] = []
    while not event_queue.empty():
        events.append(event_queue.get_nowait())

    assert json.loads(result)["success"] is False
    assert "未执行修改" in json.loads(result)["message"]
    assert events == []
    assert executed_tools == []
    assert stream_state["visible_tool_call_ids"] == set()

@pytest.mark.asyncio
async def test_resume_tool_execution_stage_blocks_unsupported_claims_before_confirmation():
    """无来源数字和技术不得进入确认卡。"""
    agent = ResumeAgent()
    stage = ResumeToolExecutionStage()
    resume = {
        "projects": [
            {
                "id": "proj_1",
                "name": "校园二手交易平台",
                "highlights": [{"id": "hl_1", "text": "用 Spring Boot 写了商品发布和搜索接口"}],
            }
        ],
        "skills": [{"id": "skill_1", "category": "后端", "items": ["Spring Boot", "MySQL"]}],
    }
    confirmation_queue: asyncio.Queue[bool] = asyncio.Queue()
    confirmation_queue.put_nowait(True)
    event_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    stream_state = {
        "visible_tool_call_ids": set(),
        "confirmed_diff_items": [],
        "confirmation_wait_ms": 0.0,
        "chunk_index": 0,
        "response_parts": [],
    }
    executed_tools: list[dict[str, Any]] = []

    result = await _review_call(stage,
        agent=agent.definition,
        run_id="run_no_quality_gate",
        call_id="call_no_quality_gate",
        tool_name="update_bullet",
        tool_input={
            "section": "projects",
            "item_id": "proj_1",
            "bullet_id": "hl_1",
            "text": "引入 Redis 与 Kafka 优化搜索链路，支撑 10万 DAU 并将延迟降低 70%",
            "reason": "贴合后端 JD",
        },
        context={
            "resume_content": resume,
            "allowed_sections": {"projects"},
            "user_message": "帮我优化这个项目经历",
        },
        confirmation_queue=confirmation_queue,
        event_queue=event_queue,
        event_callback=None,
        executed_tools=executed_tools,
        stream_state=stream_state,
    )

    events: list[dict[str, Any]] = []
    while not event_queue.empty():
        events.append(event_queue.get_nowait())

    assert json.loads(result)["success"] is False
    assert json.loads(result)["error"]["type"] == "unsupported"
    assert resume["projects"][0]["highlights"][0]["text"] == "用 Spring Boot 写了商品发布和搜索接口"
    assert events == []
    assert executed_tools == []


@pytest.mark.asyncio
async def test_auto_execute_stage_rejects_unverified_technology():
    """免确认路径也不能把技能表或岗位要求写成项目事实。"""
    agent = ResumeAgent()
    stage = ResumeToolExecutionStage()
    resume = {
        "projects": [
            {
                "id": "proj_1",
                "name": "校园二手交易平台",
                "highlights": [{"id": "hl_1", "text": "用 Spring Boot 写了商品发布和搜索接口"}],
            }
        ],
        "skills": [{"id": "skill_1", "category": "后端", "items": ["Spring Boot", "MySQL"]}],
    }
    executed_tools: list[dict[str, Any]] = []

    result = await _review_call(stage,
        agent=agent.definition,
        run_id="run_auto_no_quality_gate",
        call_id="call_auto_no_quality_gate",
        tool_name="update_bullet",
        tool_input={
            "section": "projects",
            "item_id": "proj_1",
            "bullet_id": "hl_1",
            "text": "基于 Spring Boot 设计并实现商品发布与搜索 RESTful 接口，结合 MySQL 完成商品表结构设计与索引优化，保障核心查询链路稳定高效",
            "reason": "贴合后端 JD",
        },
        context={
            "resume_content": resume,
            "allowed_sections": {"projects"},
            "user_message": (
                "帮我优化成适合投后端岗位的项目亮点。\n\n"
                "【目标岗位JD】负责接口设计、数据库优化和稳定性建设经验。"
            ),
        },
        confirmation_queue=None,
        event_queue=asyncio.Queue(),
        event_callback=None,
        executed_tools=executed_tools,
        stream_state={"visible_tool_call_ids": set(), "chunk_index": 0, "response_parts": []},
    )

    assert json.loads(result)["success"] is False
    assert json.loads(result)["error"]["type"] == "unsupported"
    assert resume["projects"][0]["highlights"][0]["text"] == "用 Spring Boot 写了商品发布和搜索接口"
    assert executed_tools[0]["success"] is False


@pytest.mark.asyncio
async def test_resume_tool_execution_stage_rejects_keyword_stuffing_with_new_skills():
    """不得为了关键词覆盖将未核实的技术写入项目。"""
    agent = ResumeAgent()
    stage = ResumeToolExecutionStage()
    resume = {
        "projects": [
            {
                "id": "proj_1",
                "name": "校园二手交易平台",
                "highlights": [{"id": "hl_1", "text": "用 Spring Boot 写了商品发布和搜索接口"}],
            }
        ],
        "skills": [{"id": "skill_1", "category": "后端", "items": ["Spring Boot", "MySQL"]}],
    }
    confirmation_queue: asyncio.Queue[bool] = asyncio.Queue()
    confirmation_queue.put_nowait(True)
    event_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    stream_state = {
        "visible_tool_call_ids": set(),
        "confirmed_diff_items": [],
        "confirmation_wait_ms": 0.0,
        "chunk_index": 0,
        "response_parts": [],
    }
    executed_tools: list[dict[str, Any]] = []

    result = await _review_call(stage,
        agent=agent.definition,
        run_id="run_low_quality_no_gate",
        call_id="call_low_quality_no_gate",
        tool_name="update_bullet",
        tool_input={
            "section": "projects",
            "item_id": "proj_1",
            "bullet_id": "hl_1",
            "text": "负责 Spring Boot、MySQL、后端、接口、系统相关工作",
            "reason": "覆盖 JD 关键词",
        },
        context={
            "resume_content": resume,
            "allowed_sections": {"projects"},
            "user_message": "帮我改得更贴后端 JD",
        },
        confirmation_queue=confirmation_queue,
        event_queue=event_queue,
        event_callback=None,
        executed_tools=executed_tools,
        stream_state=stream_state,
    )

    events: list[dict[str, Any]] = []
    while not event_queue.empty():
        events.append(event_queue.get_nowait())

    assert json.loads(result)["success"] is False
    assert json.loads(result)["error"]["type"] == "unsupported"
    assert resume["projects"][0]["highlights"][0]["text"] == "用 Spring Boot 写了商品发布和搜索接口"
    assert events == []
    assert executed_tools == []


@pytest.mark.asyncio
async def test_resume_tool_execution_stage_allows_weak_action_chain_confirmation():
    """用于验证弱动作链路候选也会进入用户确认。"""
    agent = ResumeAgent()
    stage = ResumeToolExecutionStage()
    resume = {
        "projects": [
            {
                "id": "proj_1",
                "name": "校园二手交易平台",
                "highlights": [{"id": "hl_1", "text": "用 Spring Boot 写了商品发布和搜索接口"}],
            }
        ],
        "skills": [{"id": "skill_1", "category": "后端", "items": ["Spring Boot", "MySQL"]}],
    }
    confirmation_queue: asyncio.Queue[bool] = asyncio.Queue()
    confirmation_queue.put_nowait(True)
    event_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    stream_state = {
        "visible_tool_call_ids": set(),
        "confirmed_diff_items": [],
        "confirmation_wait_ms": 0.0,
        "chunk_index": 0,
        "response_parts": [],
    }
    executed_tools: list[dict[str, Any]] = []

    result = await _review_call(stage,
        agent=agent.definition,
        run_id="run_weak_action_no_gate",
        call_id="call_weak_action_no_gate",
        tool_name="update_bullet",
        tool_input={
            "section": "projects",
            "item_id": "proj_1",
            "bullet_id": "hl_1",
            "text": "使用 Redis 后，商品搜索平均延迟从 500ms 降至 300ms，降低约 40%",
            "reason": "使用用户补充的真实事实",
        },
        context={
            "resume_content": resume,
            "allowed_sections": {"projects"},
            "user_message": "我实际用过 Redis，商品搜索平均延迟从 500ms 降到 300ms，大约降低 40%。",
        },
        confirmation_queue=confirmation_queue,
        event_queue=event_queue,
        event_callback=None,
        executed_tools=executed_tools,
        stream_state=stream_state,
    )

    events: list[dict[str, Any]] = []
    while not event_queue.empty():
        events.append(event_queue.get_nowait())

    assert json.loads(result)["success"] is True
    assert resume["projects"][0]["highlights"][0]["text"] == "使用 Redis 后，商品搜索平均延迟从 500ms 降至 300ms，降低约 40%"
    assert any(event.get("tool_pending") for event in events)
    assert any(event.get("tool_confirmed") for event in events)
    assert not any(event.get("tool_call_failed") for event in events)


@pytest.mark.asyncio
async def test_resume_tool_execution_stage_allows_resultless_bullet_confirmation():
    """用于验证缺少结果证据的 bullet 候选也会进入用户确认。"""
    agent = ResumeAgent()
    stage = ResumeToolExecutionStage()
    resume = {
        "projects": [
            {
                "id": "proj_1",
                "name": "校园二手交易平台",
                "highlights": [{"id": "hl_1", "text": "用 Spring Boot 写了商品发布和搜索接口"}],
            }
        ],
        "skills": [{"id": "skill_1", "category": "后端", "items": ["Spring Boot", "MySQL"]}],
    }
    confirmation_queue: asyncio.Queue[bool] = asyncio.Queue()
    confirmation_queue.put_nowait(True)
    event_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    stream_state = {
        "visible_tool_call_ids": set(),
        "confirmed_diff_items": [],
        "confirmation_wait_ms": 0.0,
        "chunk_index": 0,
        "response_parts": [],
    }
    executed_tools: list[dict[str, Any]] = []

    result = await _review_call(stage,
        agent=agent.definition,
        run_id="run_resultless_no_gate",
        call_id="call_resultless_no_gate",
        tool_name="update_bullet",
        tool_input={
            "section": "projects",
            "item_id": "proj_1",
            "bullet_id": "hl_1",
            "text": "基于 Spring Boot 设计并实现商品发布与搜索接口",
            "reason": "去掉口语化表达",
        },
        context={
            "resume_content": resume,
            "allowed_sections": {"projects"},
            "user_message": "这条写得太口语化了，帮我改得专业一点，不要新增没写过的东西。",
        },
        confirmation_queue=confirmation_queue,
        event_queue=event_queue,
        event_callback=None,
        executed_tools=executed_tools,
        stream_state=stream_state,
    )

    assert json.loads(result)["success"] is True
    assert resume["projects"][0]["highlights"][0]["text"] == "基于 Spring Boot 设计并实现商品发布与搜索接口"


@pytest.mark.asyncio
@pytest.mark.parametrize(("locale", "feedback", "notice"), [
    ("zh", "补充量化结果，不要只写高并发", "已收到反馈，我会重新生成修改。"),
    ("zh", "", "已取消这处修改。"),
    ("en", "Keep the original scope", "I'll revise this edit using your feedback."),
    ("en", "", "This change was rejected."),
])
async def test_resume_tool_execution_stage_returns_feedback_on_rejection(locale, feedback, notice):
    """用于验证用户反馈会作为可恢复工具结果交还给 Agent。"""
    agent = ResumeAgent()
    stage = ResumeToolExecutionStage()
    resume = {
        "work_experience": [
            {
                "id": "work_1",
                "company": "某科技公司",
                "position": "Python 开发工程师",
                "highlights": [{"id": "hl_1", "text": "维护多个后台服务"}],
            }
        ]
    }
    confirmation_queue: asyncio.Queue[object] = asyncio.Queue()
    confirmation_queue.put_nowait({
        "confirmed": False,
        "feedback": feedback,
    })
    event_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    stream_state = {
        "visible_tool_call_ids": set(),
        "confirmed_diff_items": [],
        "confirmation_wait_ms": 0.0,
        "chunk_index": 0,
        "response_parts": [],
    }
    executed_tools: list[dict[str, Any]] = []

    context = {
        "resume_content": resume,
        "locale": locale,
        "allowed_sections": {"work_experience"},
        "user_message": "这个后台服务实际支撑高并发场景",
    }

    result = await _review_call(stage,
        agent=agent.definition,
        run_id="run_feedback_reject",
        call_id="call_feedback_reject",
        tool_name="update_bullet",
        tool_input={
            "section": "work_experience",
            "item_id": "work_1",
            "bullet_id": "hl_1",
            "text": "维护多个后台服务，支撑高并发场景",
        },
        context=context,
        confirmation_queue=confirmation_queue,
        event_queue=event_queue,
        event_callback=None,
        executed_tools=executed_tools,
        stream_state=stream_state,
    )

    events: list[dict[str, Any]] = []
    while not event_queue.empty():
        events.append(event_queue.get_nowait())

    assert json.loads(result)["success"] is False
    if feedback:
        assert json.loads(result)["feedback"] == feedback
        assert feedback in json.loads(result)["error"]
    assert resume["work_experience"][0]["highlights"][0]["text"] == "维护多个后台服务"
    assert any(event.get("tool_rejected") for event in events)
    assert any(event.get("content") == notice for event in events)
    retry = execute_prepared_resume_tool_call(
        tool_name="update_bullet",
        tool_input={"section": "work_experience", "item_id": "work_1", "bullet_id": "hl_1",
                    "text": "支撑高并发场景，维护多个后台服务"},
        context={**context, "dry_run": True},
    )
    if feedback:
        assert retry["result"]["success"]
    else:
        assert stage.is_hidden_preview_failure(retry)
        assert retry["result"]["error"]["recoverable"] is False


@pytest.mark.asyncio
async def test_read_memory_auto_executes_without_confirmation(tmp_path):
    """用于验证读取记忆不需要人类确认即可直接执行。"""
    agent = ResumeAgent()
    execute_prepared_resume_tool_call(
        tool_name="update_memory",
        tool_input={
            "operation": "append",
            "scope": "user",
            "kind": "preference",
            "content": "优化简历时保持简洁，不写冗长 bullet。",
            "reason": "用户明确表达长期偏好",
        },
        context={"resume_content": {}, "user_id": 42, "memory_dir": str(tmp_path)},
    )
    stage = ResumeToolExecutionStage()
    confirmation_queue: asyncio.Queue[bool] = asyncio.Queue()
    confirmation_queue.put_nowait(False)
    event_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    stream_state = {
        "visible_tool_call_ids": set(),
        "confirmed_diff_items": [],
        "confirmation_wait_ms": 0.0,
        "chunk_index": 0,
        "response_parts": [],
    }
    executed_tools: list[dict[str, Any]] = []

    result = await _review_call(stage,
        agent=agent.definition,
        run_id="run_memory_read_auto",
        call_id="call_memory_read_auto",
        tool_name="read_memory",
        tool_input={"scope": "user"},
        context={
            "resume_content": {},
            "user_id": 42,
            "memory_dir": str(tmp_path),
        },
        confirmation_queue=confirmation_queue,
        event_queue=event_queue,
        event_callback=None,
        executed_tools=executed_tools,
        stream_state=stream_state,
    )

    events: list[dict[str, Any]] = []
    while not event_queue.empty():
        events.append(event_queue.get_nowait())

    assert "不写冗长 bullet" in str(json.loads(result))
    assert not any(event.get("tool_pending") for event in events)
    assert not any(event.get("tool_confirmed") for event in events)
    assert executed_tools[0]["success"] is True
    assert stream_state["confirmation_wait_ms"] == 0.0


@pytest.mark.asyncio
async def test_update_memory_auto_executes_without_confirmation(tmp_path):
    """用于验证更新记忆不需要人类确认即可直接执行。"""
    agent = ResumeAgent()
    stage = ResumeToolExecutionStage()
    confirmation_queue: asyncio.Queue[bool] = asyncio.Queue()
    confirmation_queue.put_nowait(False)
    event_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    stream_state = {
        "visible_tool_call_ids": set(),
        "confirmed_diff_items": [],
        "confirmation_wait_ms": 0.0,
        "chunk_index": 0,
        "response_parts": [],
    }
    executed_tools: list[dict[str, Any]] = []

    result = await _review_call(stage,
        agent=agent.definition,
        run_id="run_memory_auto",
        call_id="call_memory_auto",
        tool_name="update_memory",
        tool_input={
            "operation": "append",
            "scope": "user",
            "kind": "preference",
            "content": "优化简历时保持简洁，不写冗长 bullet。",
            "reason": "用户明确表达长期偏好",
        },
        context={
            "resume_content": {},
            "user_id": 42,
            "memory_dir": str(tmp_path),
        },
        confirmation_queue=confirmation_queue,
        event_queue=event_queue,
        event_callback=None,
        executed_tools=executed_tools,
        stream_state=stream_state,
    )

    events: list[dict[str, Any]] = []
    while not event_queue.empty():
        events.append(event_queue.get_nowait())

    memory_file = tmp_path / "42" / "resume_memory.md"
    assert "不写冗长 bullet" in memory_file.read_text(encoding="utf-8")
    assert "记忆已更新" in str(json.loads(result))
    assert not any(event.get("tool_pending") for event in events)
    assert not any(event.get("tool_confirmed") for event in events)
    assert executed_tools[0]["success"] is True
    assert stream_state["confirmation_wait_ms"] == 0.0


@pytest.mark.asyncio
async def test_update_memory_terminates_after_tool_result_without_second_llm(tmp_path):
    """终止型工具在一次 SDK 调用内完成。"""
    model = ScriptedModel([tool_message("update_memory", "memo", {
        "operation": "append", "scope": "user", "kind": "preference",
        "content": "不写冗长 bullet", "reason": "用户明确要求",
    })])
    agent = ResumeAgent(sdk_model=model)
    result = await agent.runtime.run(agent.definition, "记住不写冗长 bullet",
                                     {"user_id": 42, "memory_dir": str(tmp_path), "resume_content": {}})
    assert model.calls == 1 and "记忆" in result["content"]


@pytest.mark.asyncio
async def test_resume_tool_preview_allows_hidden_section_additions():
    """用于验证隐藏模块可以通过show_section恢复显示。"""
    agent = ResumeAgent()
    stage = ResumeToolExecutionStage()
    resume: dict[str, Any] = {
        "projects": [{"id": "proj_1", "name": "Chat Resume"}],
        "skills": [{"id": "skill_1", "category": "AI", "items": ["Agent"]}],
        "_visible_modules": ["projects"],
    }
    confirmation_queue: asyncio.Queue[bool] = asyncio.Queue()
    confirmation_queue.put_nowait(True)
    event_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    stream_state = {
        "visible_tool_call_ids": set(),
        "confirmed_diff_items": [],
        "confirmation_wait_ms": 0.0,
        "chunk_index": 0,
        "response_parts": [],
    }
    executed_tools: list[dict[str, Any]] = []

    result = await _review_call(stage,
        agent=agent.definition,
        run_id="run_hidden_preview",
        call_id="call_hidden_skills",
        tool_name="show_section",
        tool_input={
            "section": "skills",
            "reason": "恢复技能板块",
        },
        context={"resume_content": resume, "allowed_sections": {"projects"}},
        confirmation_queue=confirmation_queue,
        event_queue=event_queue,
        event_callback=None,
        executed_tools=executed_tools,
        stream_state=stream_state,
    )

    events: list[dict[str, Any]] = []
    while not event_queue.empty():
        events.append(event_queue.get_nowait())

    assert json.loads(result)["success"] is True
    assert json.loads(result)["updated_section"] == "skills"
    assert any(event.get("tool_pending") for event in events)
    assert not any(event.get("tool_call_failed") for event in events)
    assert executed_tools[0]["success"] is True
    assert "skills" in resume["_visible_modules"]
    assert resume["skills"][0] == {"id": "skill_1", "category": "AI", "items": ["Agent"]}


def test_english_tool_copy_checks_generated_fields_only():
    """英文追问和理由不能切回中文，简历原文和人名允许保留。"""
    from app.agents.resume.turn_context import needs_english_retry

    assert needs_english_retry("ask_user", {"question": "Which?", "options": ["暂不添加"]})
    assert needs_english_retry("add_bullet", {"reason": "补充相关经验"})
    assert not needs_english_retry("add_bullet", {"text": "张三", "reason": "Improve clarity"})
    assert not needs_english_retry("ask_user", {"question": "Did you work at 北京大学?", "options": ["Yes", "No"]})


@pytest.mark.asyncio
async def test_rejection_skips_already_prepared_sdk_retry_until_next_user_turn():
    """Declining the first card should skip a queued synonym, even with parameter aliases."""
    agent = ResumeAgent()
    stage = ResumeToolExecutionStage()
    queue = asyncio.Queue()
    queue.put_nowait(False)
    queue.put_nowait(True)
    state = _new_test_stream_state()
    context = {"resume_content": {"work_experience": [{"id": "job", "highlights": [
        {"id": "b", "text": "Partnered with product managers to investigate repeat purchases."},
        {"id": "other", "text": "Prepared reports."},
    ]}]}}
    args: dict[str, Any] = dict(agent=agent.definition, run_id="review", tool_name="update_bullet",
                                context=context, confirmation_queue=queue, event_queue=None,
                                event_callback=None, executed_tools=[], stream_state=state)
    first = {"section": "work", "item_id": "job", "highlight_id": "b",
             "text": "Analyzed repeat purchases with product managers."}
    retry = {"section": "work_experience", "item_id": "job", "bullet_id": "b",
             "text": "Investigated repeat purchases with product managers."}
    assert await stage.prepare_sdk_tool_approval(**args, call_id="one", tool_input=first)
    assert await stage.prepare_sdk_tool_approval(**args, call_id="two", tool_input=retry)
    assert not (await stage.handle_sdk_tool_approval(**args, call_id="one"))[0]
    assert not (await stage.handle_sdk_tool_approval(**args, call_id="two"))[0]
    assert queue.qsize() == 1
    assert not await stage.prepare_sdk_tool_approval(**args, call_id="three", tool_input=retry)
    other = {**retry, "bullet_id": "other", "text": "Prepared weekly reports."}
    assert await stage.prepare_sdk_tool_approval(**args, call_id="four", tool_input=other)
    _build_test_turn_inputs(agent, user_message="Try again", context=context, state=_new_test_stream_state())
    assert await stage.prepare_sdk_tool_approval(**args, call_id="five", tool_input=retry)


@pytest.mark.asyncio
async def test_provider_error_cannot_complete_stream():
    """模型异常必须传播到持久化层。"""
    class BrokenModel(ScriptedModel):
        """模拟模型断流。"""
        async def next_output(self, *args):
            """抛出真实流异常。"""
            raise RuntimeError("Model stream interrupted")

    agent = ResumeAgent(sdk_model=BrokenModel([]))
    with pytest.raises(RuntimeError, match="Model stream interrupted"):
        async for _ in agent.optimize_stream("优化", {}):
            pass

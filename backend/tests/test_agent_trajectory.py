"""Agent 轨迹测试：mock LLM → 验证工具选择和执行路径。

核心思路：不调用真实 LLM，而是注入预设的 LLM 响应（含 tool_call），
验证 Agent 是否正确选择了工具、执行了工具、处理了结果。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents.resume.agent import ResumeAgent
from evals.run_local import ScriptedModel, text_message as _text_msg, tool_message


SAMPLE_RESUME: dict[str, Any] = {
    "personal_info": {"name": "张三", "email": "z@s.com"},
    "summary": {"text": "3 年前端工程师"},
    "work_experience": [
        {
            "id": "work_1",
            "company": "某公司",
            "title": "前端工程师",
            "highlights": [
                {"id": "hl_1", "text": "负责前端开发"},
            ],
        }
    ],
    "projects": [
        {
            "id": "proj_1",
            "name": "增长平台",
            "highlights": [
                {"id": "proj_hl_1", "text": "搭建数据分析看板"},
            ],
        }
    ],
    "skills": [{"id": "sk_1", "category": "前端", "items": ["React", "TypeScript"]}],
}


# ── Mock LLM 流构造工具 ─────────────────────────────────────


def _tool_msg(tool_name: str, arguments: dict[str, Any]) -> list[Any]:
    """构造一轮 SDK 工具调用。"""
    return tool_message(tool_name, "call_test", arguments)


async def _run_trajectory(
    user_message: str,
    *,
    resume_content: dict[str, Any] | None = None,
    llm_messages: list[list[Any]],
) -> dict[str, Any]:
    """运行一次 Agent 轨迹并收集工具调用记录。"""
    fake_stream = ScriptedModel(llm_messages)
    agent = ResumeAgent(sdk_model=fake_stream)
    result = await agent.optimize(user_message, resume_content or SAMPLE_RESUME)
    return {
        "content": result["content"],
        "tool_calls": result["tool_calls"],
        "llm_call_count": fake_stream.calls,
        "tool_names_seen": fake_stream.tool_names_seen,
    }


# ── P0 轨迹测试 ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_trajectory_optimize_bullet_calls_update_bullet():
    """用户说'优化这条亮点' → Agent 应调用 update_bullet。"""
    result = await _run_trajectory(
        "帮我优化工作经历的第一条亮点，事实是主导前端架构重构，首屏加载提速 35%",
        llm_messages=[
            _tool_msg("update_bullet", {
                "section": "work_experience",
                "item_id": "work_1",
                "bullet_id": "hl_1",
                "text": "主导前端架构重构，首屏加载提速 35%",
                "reason": "补充量化结果",
            }),
            _text_msg("已完成优化，补充了量化结果。"),
        ],
    )

    assert len(result["tool_calls"]) == 1
    tc = result["tool_calls"][0]
    assert tc["name"] == "优化要点"
    assert tc["success"] is True
    assert result["llm_call_count"] == 2


@pytest.mark.asyncio
async def test_trajectory_add_new_bullet_calls_add_bullet():
    """用户说'加一条亮点' → Agent 应调用 add_bullet。"""
    result = await _run_trajectory(
        "在工作经历中加一条关于性能优化的亮点，事实是搭建前端性能监控体系，覆盖 30+ 关键链路",
        llm_messages=[
            _tool_msg("add_bullet", {
                "section": "work_experience",
                "item_id": "work_1",
                "text": "搭建前端性能监控体系，覆盖 30+ 关键链路",
                "reason": "用户要求新增",
            }),
            _text_msg("已添加。"),
        ],
    )

    assert len(result["tool_calls"]) == 1
    assert result["tool_calls"][0]["name"] == "新增要点"
    assert result["tool_calls"][0]["success"] is True


@pytest.mark.asyncio
async def test_trajectory_delete_bullet_calls_remove_bullet():
    """用户说'删除这条亮点' → Agent 应调用 remove_bullet。"""
    result = await _run_trajectory(
        "删掉工作经历的第一条亮点",
        llm_messages=[
            _tool_msg("remove_bullet", {
                "section": "work_experience",
                "item_id": "work_1",
                "bullet_id": "hl_1",
                "reason": "用户要求删除",
            }),
            _text_msg("已删除。"),
        ],
    )

    assert len(result["tool_calls"]) == 1
    assert result["tool_calls"][0]["name"] == "删除要点"


@pytest.mark.asyncio
async def test_trajectory_consultation_returns_text_without_tools():
    """用户只问问题 → Agent 应直接回复文字，不调用工具。"""
    result = await _run_trajectory(
        "简历里要不要写项目链接？",
        llm_messages=[
            _text_msg("建议加上项目链接，尤其是开源项目。"),
        ],
    )

    assert len(result["tool_calls"]) == 0
    assert len(result["content"]) > 0
    assert result["llm_call_count"] == 1


@pytest.mark.asyncio
async def test_trajectory_rejects_unknown_tool():
    """LLM 调用不存在的工具 → Agent 应返回错误而非崩溃。"""
    result = await _run_trajectory(
        "优化简历",
        llm_messages=[
            _tool_msg("nonexistent_tool", {"some_arg": "value"}),
            _text_msg("抱歉，发生了错误。"),
        ],
    )

    assert len(result["tool_calls"]) == 1
    tc = result["tool_calls"][0]
    assert tc["success"] is False


@pytest.mark.asyncio
async def test_trajectory_update_summary_for_summary_edit():
    """用户说'改个人总结' → Agent 应调用 update_summary。"""
    result = await _run_trajectory(
        "帮我改一下个人总结，事实是优化 React 生态实践，支撑前端性能提升",
        llm_messages=[
            _tool_msg("update_summary", {
                "text": "优化 React 生态实践，支撑前端性能提升",
                "reason": "用户要求修改总结",
            }),
            _text_msg("已更新个人总结。"),
        ],
    )

    assert len(result["tool_calls"]) == 1
    assert result["tool_calls"][0]["name"] == "优化总结"
    assert result["tool_calls"][0]["success"] is True


@pytest.mark.asyncio
async def test_trajectory_multi_turn_react_loop():
    """Agent 执行两轮工具调用后收尾 → 验证多 turn ReAct 路径。"""
    result = await _run_trajectory(
        "优化工作经历的亮点，然后更新个人总结，事实是接口响应提速 40%，前端性能链路支撑核心体验提升",
        llm_messages=[
            _tool_msg("update_bullet", {
                "section": "work_experience",
                "item_id": "work_1",
                "bullet_id": "hl_1",
                "text": "主导前端架构重构，接口响应提速 40%",
                "reason": "补充量化数据",
            }),
            _tool_msg("update_summary", {
                "text": "优化前端性能链路，支撑核心体验提升",
                "reason": "与优化后的亮点对齐",
            }),
            _text_msg("已完成两处修改。"),
        ],
    )

    assert len(result["tool_calls"]) == 2
    assert result["tool_calls"][0]["name"] == "优化要点"
    assert result["tool_calls"][1]["name"] == "优化总结"
    assert result["llm_call_count"] == 3


@pytest.mark.asyncio
async def test_trajectory_tools_exposed_match_profile():
    """LLM 收到的工具列表应匹配 resume_edit profile。"""
    result = await _run_trajectory(
        "分析一下简历",
        llm_messages=[_text_msg("好的。")],
    )

    assert len(result["tool_names_seen"]) >= 1
    tool_names = result["tool_names_seen"][0]
    assert "update_bullet" in tool_names
    assert "add_bullet" in tool_names
    assert "remove_bullet" in tool_names
    assert "update_summary" in tool_names

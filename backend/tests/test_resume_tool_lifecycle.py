"""用于覆盖 Resume 工具调用生命周期的深接口。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents.resume.agent import ResumeAgent  # noqa: E402
from evals.run_local import ScriptedModel, text_message, tool_message


@pytest.mark.asyncio
async def test_tool_lifecycle_request_runs_confirmed_tool_call() -> None:
    """通过 SDK 完整验证简历项目修改。"""
    resume: dict[str, Any] = {
        "projects": [
            {
                "id": "proj_1",
                "name": "Chat Resume",
                "highlights": [{"id": "hl_1", "text": "实现简历编辑"}],
            }
        ]
    }
    confirmation_queue: asyncio.Queue[bool] = asyncio.Queue()
    confirmation_queue.put_nowait(True)
    model = ScriptedModel([tool_message("update_bullet", "call_1", {
        "section": "projects", "item_id": "proj_1", "bullet_id": "hl_1",
        "text": "实现流式 Agent 简历编辑，减少用户手动修改时间 40%", "reason": "补充量化结果",
    }), text_message("已完成。")])
    agent = ResumeAgent(sdk_model=model)
    events = [e async for e in agent.optimize_stream(
        "减少手动修改时间 40%", resume, allowed_sections={"projects"}, confirmation_queue=confirmation_queue,
    )]
    assert model.calls == 2
    assert resume["projects"][0]["highlights"][0]["text"] == (
        "实现流式 Agent 简历编辑，减少用户手动修改时间 40%"
    )
    assert any(event.get("tool_pending") for event in events)
    assert any(event.get("tool_confirmed") for event in events)

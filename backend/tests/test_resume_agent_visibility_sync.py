"""用于验证简历 Agent 持久化模块同步 layout_config 并剥离传输 meta。"""

from __future__ import annotations

from typing import Any
import pytest

from app.services.agent.resume_agent_persistence import ResumeAgentPersistence


class _FakeResumeService:
    """用于记录 update 调用而不触达数据库。"""

    def __init__(self) -> None:
        """用于初始化调用记录。"""
        self.updates: list[tuple[int, dict[str, Any]]] = []

    def update(self, resume_id: int, payload: dict[str, Any], *, owner_id: int, revision: int) -> None:
        """用于记录一次更新调用。"""
        self.updates.append((resume_id, payload))

    def update_layout(self, resume_id: int, layout: dict) -> None:
        """记录排版写入。"""
        self.updates.append((resume_id, {"layout_config": layout}))


class _FakeResume:
    """用于提供带 layout_config 的简历桩。"""

    def __init__(self, layout_config: dict[str, Any] | None) -> None:
        """用于初始化 layout_config。"""
        self.layout_config = layout_config


def test_persist_strips_visibility_meta_and_skips_when_content_unchanged() -> None:
    """用于验证仅 _visible_modules 变化时不落库内容，且持久化内容不含该 meta。"""
    service = _FakeResumeService()
    persistence = ResumeAgentPersistence(service)
    original = {"summary": {"text": "hi"}}
    latest = {"summary": {"text": "hi"}, "_visible_modules": ["summary"]}

    persistence.persist_resume_if_changed(
        resume_id=1,
        latest_resume_content=latest,
        original_resume=original, owner_id=2, revision=1,
    )

    assert service.updates == []


def test_persist_writes_clean_content_when_changed() -> None:
    """用于验证内容变化时落库的 content 已剥离 _visible_modules。"""
    service = _FakeResumeService()
    persistence = ResumeAgentPersistence(service)
    original = {"summary": {"text": "hi"}}
    latest = {"summary": {"text": "changed"}, "_visible_modules": ["summary"]}

    persistence.persist_resume_if_changed(
        resume_id=7,
        latest_resume_content=latest,
        original_resume=original, owner_id=2, revision=1,
    )

    assert len(service.updates) == 1
    resume_id, payload = service.updates[0]
    assert resume_id == 7
    assert "_visible_modules" not in payload["content"]
    assert payload["content"] == {"summary": {"text": "changed"}}


def test_sync_visibility_merges_into_layout_config_when_changed() -> None:
    """用于验证可见模块变化时合并写入 layout_config，保留其它布局字段。"""
    service = _FakeResumeService()
    persistence = ResumeAgentPersistence(service)
    resume = _FakeResume({"spacingScale": 0.7, "visibleModules": ["personal", "summary"]})

    persistence.sync_visibility_if_changed(
        resume=resume,
        resume_id=3,
        request_visible=["personal", "summary"],
        latest_resume_content={"_visible_modules": ["personal"]},
    )

    assert len(service.updates) == 1
    resume_id, payload = service.updates[0]
    assert resume_id == 3
    assert payload["layout_config"]["visibleModules"] == ["personal"]
    assert payload["layout_config"]["spacingScale"] == 0.7


def test_sync_visibility_noop_when_unchanged() -> None:
    """用于验证可见模块未变化时不触发 layout_config 写入。"""
    service = _FakeResumeService()
    persistence = ResumeAgentPersistence(service)
    resume = _FakeResume({"visibleModules": ["personal", "summary"]})

    persistence.sync_visibility_if_changed(
        resume=resume,
        resume_id=3,
        request_visible=["personal", "summary"],
        latest_resume_content={"_visible_modules": ["personal", "summary"]},
    )

    assert service.updates == []


def test_allowed_sections_prefer_visible_modules_mapping() -> None:
    """用于验证工具可编辑板块按可见模块映射，而不是按空 content key 误判。"""
    service = _FakeResumeService()
    persistence = ResumeAgentPersistence(service)

    allowed = persistence.allowed_sections(
        {"summary": {"text": ""}},
        visible_modules=["personal", "education", "work", "projects", "skills"],
    )

    assert "education" in allowed
    assert "work_experience" in allowed
    assert "personal_info" in allowed
    assert "work" not in allowed


@pytest.mark.asyncio
async def test_approved_content_is_saved_before_the_next_decision(monkeypatch):
    """A reload during the second card sees only committed changes."""
    from types import SimpleNamespace
    from unittest.mock import Mock
    from app.services.agent import resume_agent_run as run

    resume = SimpleNamespace(content={"summary": {"text": "original"}}, owner_id=2, layout_config={}, revision=1)
    service = Mock()
    service.get_by_id.return_value = resume
    monkeypatch.setattr(run, "ResumeService", lambda db: service)
    agent = run.ResumeAgentRunOrchestrator(Mock(), agent_factory=Mock())
    monkeypatch.setattr(agent, "_commit_revision", Mock())
    monkeypatch.setattr(agent, "_create_session", Mock())
    monkeypatch.setattr(agent, "_record_stream_event", lambda *args, event, **kw: event)
    saved = {"summary": {"text": "accepted"}}

    async def events(**kwargs):
        """Model approval and a second proposal that is later rejected."""
        yield {"tool_pending": True}
        yield {"tool_confirmed": True, "resume_content": saved}
        yield {"tool_pending": True}
        yield {"tool_rejected": True}

    monkeypatch.setattr(agent, "_run_harness_stream", events)
    request = run.ResumeAgentStreamInput(message="edit", resume_id=1, user_id=2, request_id=None)
    stream = agent._run_stream(request=request, session_id="test", confirmation_queue=None)
    await anext(stream)
    await anext(stream)
    service.update.assert_not_called()
    assert (await anext(stream))["tool_confirmed"]
    service.update.assert_called_once_with(1, {"content": saved}, owner_id=2, revision=1)
    assert (await anext(stream))["tool_pending"]
    async for _ in stream:
        pass
    service.update.assert_called_once()

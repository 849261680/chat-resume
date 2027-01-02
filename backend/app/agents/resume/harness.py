"""用于把流式 Agent 执行和持久化会话编排到一起。"""

from __future__ import annotations

import asyncio
import logging
from inspect import signature
from contextlib import aclosing, suppress
from typing import Any, AsyncGenerator, AsyncIterator

from sqlalchemy.orm import Session

from app.agents.resume.agent import ResumeAgent
from app.agents.resume.stream_events import text_delta_event
from app.agents.resume.recovery import recover_resume_session
from app.infra.database import run_db
from app.state.store import AgentSessionStore
from app.types.stream import ResumeStreamEvent

logger = logging.getLogger(__name__)


def _plain_text(event: ResumeStreamEvent) -> bool:
    """只合并纯展示文本，保留工具、上下文和状态事件的边界。"""
    return (event.get("event_type") == "text_delta" and bool(event.get("content"))
            and not any(v for k, v in event.items() if k not in {"event_type", "content"}))


async def _text_blocks(source: AsyncIterator[ResumeStreamEvent]) -> AsyncGenerator[ResumeStreamEvent, None]:
    """首字立即交付。只在有待发文本时调度一次刷新，模型停顿也不阻塞显示。"""
    loop = asyncio.get_running_loop()
    ready: asyncio.Queue[ResumeStreamEvent | None] = asyncio.Queue()
    pending: list[str] = []
    timer: asyncio.TimerHandle | None = None
    next_frame = 0.0

    def flush() -> None:
        """在事件边界或显示帧到达时提交完整文本块。"""
        nonlocal timer, next_frame
        if timer is not None:
            timer.cancel()
            timer = None
        if pending:
            ready.put_nowait(text_delta_event(content="".join(pending)))
            pending.clear()
            next_frame = loop.time() + 0.05

    def accept(event: ResumeStreamEvent) -> None:
        """保持工具、确认及上下文事件与前后文本的顺序。"""
        nonlocal timer, next_frame
        if not _plain_text(event):
            flush()
            ready.put_nowait(event)
            next_frame = 0.0
            return
        pending.append(event.get("content") or "")
        if loop.time() >= next_frame:
            flush()
        elif timer is None:
            timer = loop.call_at(next_frame, flush)

    async def produce() -> None:
        """在同一任务中遍历模型流，结束或异常时交付余下文本。"""
        try:
            async for event in source:
                accept(event)
        finally:
            flush()
            ready.put_nowait(None)

    producer = asyncio.create_task(produce())
    try:
        while (event := await ready.get()) is not None:
            yield event
        await producer
    finally:
        if not producer.done():
            producer.cancel()
            with suppress(asyncio.CancelledError):
                await producer


class ResumeAgentHarness:
    """用于管理简历 Agent 的 session 生命周期和事件落库。"""

    def __init__(
        self,
        db: Session,
        session_store: AgentSessionStore | None = None,
    ):
        """用于初始化持久化编排层依赖。"""
        self.db = db
        self.session_store = session_store or AgentSessionStore(db)

    def create_resume_session(
        self,
        *,
        session_id: str,
        user_id: int,
        resume_id: int,
        user_message: str,
        visible_modules: list[str],
        revision: int = 1,
        conversation_locale: str = "zh",
    ) -> None:
        """用于创建一次新的简历优化 session 并记录首条用户消息。"""
        logger.debug(
            "ResumeAgentHarness create_resume_session resume_id=%s user_id=%s",
            resume_id,
            user_id,
        )
        with self.session_store.transaction() as store:
            store.create_session(
                session_id=session_id,
                user_id=user_id,
                resume_id=resume_id,
                task_type="resume_optimization",
                status="running",
                metadata={
                    "visible_modules": visible_modules,
                    "agent_type": "resume",
                    "resume_revision": revision,
                    "conversation_locale": conversation_locale,
                },
            )
            store.append_event(
                session_id=session_id,
                event_type="user_message",
                source="user",
                payload={"content": user_message},
            )

    async def run_resume_stream(
        self,
        *,
        session_id: str,
        agent: ResumeAgent,
        user_message: str,
        resume_content: dict[str, Any],
        conversation_history: list[dict[str, str]],
        confirmation_queue: asyncio.Queue | None,
        allowed_sections: set[str],
        event_callback=None,
        user_id: int | None = None,
        resume_id: int | None = None,
        list_job_posts_reader=None,
        read_job_post_reader=None,
        visible_modules: list[str] | None = None,
        locale: str = "zh",
    ) -> AsyncIterator[ResumeStreamEvent]:
        """用于驱动简历 Agent 流式运行并同步写入会话事件。"""
        final_content_parts: list[str] = []
        latest_resume_content: dict[str, Any] | None = None
        logger.debug("ResumeAgentHarness run_resume_stream started")

        try:
            agent_kwargs: dict[str, Any] = {"user_id": user_id}
            if self._agent_accepts_kwarg(agent, "locale"):
                agent_kwargs["locale"] = locale
            if resume_id is not None:
                agent_kwargs["resume_id"] = resume_id
            supports_list_reader = self._agent_accepts_kwarg(
                agent,
                "list_job_posts_reader",
            )
            supports_read_reader = self._agent_accepts_kwarg(
                agent,
                "read_job_post_reader",
            )
            if list_job_posts_reader is not None and supports_list_reader:
                agent_kwargs["list_job_posts_reader"] = list_job_posts_reader
            if read_job_post_reader is not None and supports_read_reader:
                agent_kwargs["read_job_post_reader"] = read_job_post_reader
            if visible_modules is not None and self._agent_accepts_kwarg(
                agent,
                "visible_modules",
            ):
                agent_kwargs["visible_modules"] = visible_modules
            source = agent.optimize_stream(
                user_message=user_message,
                resume_content=resume_content,
                conversation_history=conversation_history,
                confirmation_queue=confirmation_queue,
                allowed_sections=allowed_sections,
                event_callback=event_callback,
                **agent_kwargs,
            )
            async with aclosing(_text_blocks(source)) as blocks:
                async for event in blocks:
                    latest_resume_content = await self._record_resume_stream_event(
                        session_id=session_id,
                        event=event,
                        final_content_parts=final_content_parts,
                        latest_resume_content=latest_resume_content,
                    )
                    yield event
        except Exception as exc:
            logger.exception("ResumeAgentHarness run_resume_stream failed")
            await run_db(self.db, self.record_failure, session_id, exc)
            raise
        except asyncio.CancelledError:
            await run_db(self.db, self.record_cancelled, session_id)
            raise

        await run_db(self.db, self.complete_resume_session,
            session_id=session_id,
            final_content="".join(final_content_parts),
            latest_resume_content=latest_resume_content,
        )
        logger.debug("ResumeAgentHarness run_resume_stream completed")

    @staticmethod
    def _agent_accepts_kwarg(agent: ResumeAgent, name: str) -> bool:
        """用于兼容测试桩和旧 Agent 实现的可选上下文字段。"""
        parameters = signature(agent.optimize_stream).parameters
        return name in parameters

    def record_failure(self, session_id: str, exc: Exception) -> None:
        """用于在流式执行失败时更新会话状态并记录失败事件。"""
        if not self.session_store.get_session(session_id):
            return
        logger.error("ResumeAgentHarness record_failure error=%s", exc)
        self.session_store.update_status(
            session_id,
            "failed",
            failed_reason=str(exc),
        )
        self.session_store.append_event(
            session_id=session_id,
            event_type="session_failed",
            source="system",
            payload={"error": str(exc)},
        )

    def record_cancelled(self, session_id: str) -> None:
        """用于在用户主动停止流式执行时收敛 session 状态。"""
        if not self.session_store.get_session(session_id):
            return
        logger.info("ResumeAgentHarness record_cancelled session_id=%s", session_id)
        self.session_store.update_status(
            session_id,
            "cancelled",
            failed_reason="user_cancelled",
            clear_current_step=True,
        )
        self.session_store.append_stream_event(
            session_id=session_id,
            payload={"event_type": "done", "done": True, "cancelled": True},
        )
        self.session_store.append_event(
            session_id=session_id,
            event_type="session_cancelled",
            source="system",
            payload={"reason": "user_cancelled"},
        )

    def complete_resume_session(
        self,
        *,
        session_id: str,
        final_content: str,
        latest_resume_content: dict[str, Any] | None,
    ) -> None:
        """用于在流式执行结束后补齐最终回复和完成事件。"""
        logger.debug(
            "ResumeAgentHarness complete_resume_session has_checkpoint=%s",
            latest_resume_content is not None,
        )
        with self.session_store.transaction() as store:
            if final_content:
                store.append_event(
                    session_id=session_id,
                    event_type="agent_response",
                    source="resume_agent",
                    payload={"content": final_content},
                )
            if latest_resume_content is not None:
                store.append_event(
                    session_id=session_id,
                    event_type="checkpoint_saved",
                    source="resume_agent",
                    payload={"resume_content": latest_resume_content},
                )
            store.update_status(session_id, "completed")
            store.append_event(
                session_id=session_id,
                event_type="session_completed",
                source="system",
                payload={},
            )

    def resume_session(
        self,
        *,
        session_id: str,
        resume_content: dict[str, Any],
        allowed_sections: set[str],
    ) -> dict[str, Any]:
        """用于把恢复请求转交给恢复模块执行。"""
        return recover_resume_session(
            session_store=self.session_store,
            session_id=session_id,
            resume_content=resume_content,
            allowed_sections=allowed_sections,
        )

    async def _record_resume_stream_event(
        self,
        *,
        session_id: str,
        event: ResumeStreamEvent,
        final_content_parts: list[str],
        latest_resume_content: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """用于把 runtime 事件映射成 session 状态和事件日志。"""
        if event.get("error"):
            raise RuntimeError(str(event["error"]))
        content = event.get("content")
        if content:
            final_content_parts.append(content)

        resume_content = event.get("resume_content")
        if isinstance(resume_content, dict):
            latest_resume_content = resume_content

        if not _plain_text(event):
            await run_db(self.db, self._record_control_event, session_id, event)
        return latest_resume_content

    def _record_control_event(self, session_id: str, event: ResumeStreamEvent) -> None:
        """记录工具和确认状态，纯文本只由外层持久化一次。"""
        if event.get("tool_pending"):
            self.session_store.update_status(
                session_id,
                "waiting_confirmation",
                current_step=event.get("call_id"),
            )
            self.session_store.append_event(
                session_id=session_id,
                event_type="tool_call_previewed",
                source="resume_agent",
                payload={
                    "call_id": event.get("call_id"),
                    "tool_id": event.get("tool_id"),
                    "tool_name": event.get("tool_name"),
                    "tool_display_name": event.get("tool_display_name"),
                    "tool_input": event.get("tool_input"),
                    "tool_call": event.get("tool_call"),
                    "diff_summary": event.get("diff_summary"),
                    "diff_items": event.get("diff_items"),
                },
            )
            return

        if event.get("tool_confirmed") or event.get("tool_rejected"):
            confirmed = bool(event.get("tool_confirmed"))
            self.session_store.append_confirmation_event(
                session_id=session_id,
                call_id=event.get("call_id") or "",
                confirmed=confirmed,
                tool_name=event.get("tool_name"),
            )
            if confirmed:
                self.session_store.update_status(session_id, "running")
            return

        if event.get("tool_call_failed"):
            self.session_store.append_event(
                session_id=session_id,
                event_type="tool_call_failed",
                source="resume_agent",
                payload={
                    "call_id": event.get("call_id"),
                    "tool_name": event.get("tool_name"),
                    "result": event.get("result"),
                    "display_message": event.get("display_message"),
                },
            )
            return

        if event.get("display_message") and event.get("result") is not None:
            self.session_store.append_event(
                session_id=session_id,
                event_type="tool_call_finished",
                source="resume_agent",
                payload={
                    "call_id": event.get("call_id"),
                    "tool_name": event.get("tool_name"),
                    "result": event.get("result"),
                    "display_message": event.get("display_message"),
                },
            )


__all__ = ["ResumeAgentHarness"]

"""用于承载一次 Resume Agent 运行、恢复和事件回放的生命周期。"""

from __future__ import annotations

import logging
from time import perf_counter
from collections.abc import AsyncIterator, Callable
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import Any, cast
from uuid import uuid4

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.agents.resume.language import conversation_language, notice
from app.agents.resume.harness import ResumeAgentHarness
from app.infra.database import run_db
from app.infra.db_request_logging import get_request_metrics
from app.infra.request_context import log_context
from app.runtime.resume_trace import operation, tool_event
from app.runtime.permissions import confirmation_manager
from app.services.agent.resume_agent_persistence import ResumeAgentPersistence
from app.services.domain import ResumeService
from app.state import AgentSessionStore
from app.types.stream import (
    ResumeStreamEvent,
    session_started_event,
    stream_done_event,
    stream_error_event,
)

logger = logging.getLogger(__name__)

_RESUME_SNAPSHOT_KEYWORDS = (
    "复述",
    "重复一遍",
    "当前简历",
    "现在的简历",
    "我的简历内容",
    "完整内容",
    "列出我的简历",
    "把我的简历写出来",
)
@dataclass(frozen=True)
class ResumeAgentStreamInput:
    """用于承载一次简历 Agent 流式会话的应用层输入。"""

    message: str
    resume_id: int
    user_id: int
    request_id: str | None
    client_request_id: str | None = None
    chat_history: list[dict[str, str]] = field(default_factory=list)
    visible_modules: list[str] = field(default_factory=list)
    agent_type: str = "resume"
    is_interview: bool = False
    locale: str = "zh"
    conversation_locale: str | None = None

    @property
    def reply_locale(self) -> str:
        """Keep UI locale available for old requests without resolved conversation metadata."""
        return self.conversation_locale or self.locale

    def agent_message(self) -> str:
        """首轮优先交付可确认的改写，指令不写入聊天记录。"""
        if self.client_request_id != "ai_first_analysis":
            return self.message
        return (
            f"{self.message}\nGive one short observation. Use plain language without internal IDs. "
            "If a meaningful rewrite is possible, propose one update_bullet before asking questions. "
            "Choose a role-relevant improvement and lead with the measured result when available. "
            "Preserve facts and numbers. Do not infer steps, deliverables or outcomes. "
            "Put the outcome in the FIRST clause, before the method. Verify reason against the change. "
            "If a bullet already leads with the result and explains how, leave it alone. "
            "If all are strong, give a one-sentence explanation only. No questions or tools. "
            "If too vague, use ask_user for ONE specific action only, with short neutral options, no assumed achievements. "
            f"Reply in {'English' if self.reply_locale == 'en' else 'Chinese'}, including questions and reasons. "
            "Preserve the original language of each resume passage."
        )


class ResumeAgentRunOrchestrator:
    """用于把一次 Resume Agent 运行的 session、事件和持久化收敛到同一 Module。"""

    def __init__(
        self,
        db: Session,
        *,
        agent_factory: Callable[[], Any],
        confirmation_sessions: Any = confirmation_manager,
    ):
        """用于初始化运行生命周期所需依赖。"""
        self.db = db
        self.agent_factory = agent_factory
        self.confirmation_sessions = confirmation_sessions
        self._reset_metrics()

    def _reset_metrics(self) -> None:
        """初始化本轮持久化计数，独立执行写入时也可记录。"""
        self._write_ms = 0.0
        self._blocks = 0
        self._prepare_ms = 0.0
        self._save_ms = 0.0

    async def stream_events(
        self,
        request: ResumeAgentStreamInput,
    ) -> AsyncIterator[ResumeStreamEvent]:
        """用于驱动一次完整 Resume Agent SSE 运行。"""
        self.ensure_stream_supported(request)
        session_id = uuid4().hex
        started = perf_counter()
        self._reset_metrics()
        confirmation_queue = self.confirmation_sessions.create(session_id)
        try:
            async for event in self._stream_events_with_context(
                request=request,
                session_id=session_id,
                confirmation_queue=confirmation_queue,
            ):
                yield event
        finally:
            self.confirmation_sessions.remove(session_id)
            metrics = get_request_metrics()
            logger.info("resume_agent.stream.persistence prepare_ms=%.2f save_ms=%.2f blocks=%d write_ms=%.2f total_ms=%.2f sql=%d sql_ms=%.2f",
                        self._prepare_ms, self._save_ms,
                        self._blocks, self._write_ms, (perf_counter() - started) * 1000,
                        metrics.query_count if metrics else 0, metrics.query_ms_total if metrics else 0,
                        extra={"session_id": session_id})

    def resume_session(self, *, session_id: str, user_id: int) -> dict[str, Any]:
        """用于恢复因工具确认中断而暂停的简历 Agent session。"""
        store = AgentSessionStore(self.db, commit=False)
        session = store.get_session(session_id)
        self._ensure_resume_session_access(session, session_id=session_id, user_id=user_id)
        with operation("session.resume", session_id) as data:
            result = self._resume_authorized(store, session, session_id, user_id)
            data["applied"] = result["applied"]
            return result

    def _resume_authorized(self, store: AgentSessionStore, session: Any, session_id: str, user_id: int):
        """Restore an authorized checkpoint and commit its decision."""
        resume_id = self._resume_id_from_session(session, session_id=session_id)

        resume_service = ResumeService(self.db)
        resume = self._get_resume_for_user(
            resume_service,
            resume_id=resume_id,
            user_id=user_id,
        )
        revision = resume.revision
        persistence = ResumeAgentPersistence(resume_service)
        resume_content = persistence.load_resume_content(resume)
        original_resume = deepcopy(resume_content)

        if (session.metadata_json or {}).get("resume_revision", 1) != revision:
            raise HTTPException(409, notice("conflict", (session.metadata_json or {}).get("conversation_locale", "zh")))

        result = ResumeAgentHarness(self.db, session_store=store).resume_session(
            session_id=session_id,
            resume_content=resume_content,
            allowed_sections=persistence.allowed_sections(resume_content),
        )
        if not result["success"]:
            if result.get("timed_out"):
                with operation("session.commit"):
                    self.db.commit()
                raise HTTPException(504, {"code": "recovery_timeout", "message": result["message"]})
            if "tool_result" in result:
                self.db.commit()
            else:
                self.db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=result["message"],
            )

        latest_resume_content = result["resume_content"]
        if result.get("applied"):
            persistence.persist_resume_if_changed(
                owner_id=user_id,
                revision=revision,
                resume_id=resume_id,
                latest_resume_content=latest_resume_content,
                original_resume=original_resume,
            )

            from app.services.resume_progress import fingerprint
            if fingerprint(resume.content or {}) != fingerprint(original_resume):
                resume.applied_digest = fingerprint(resume.content or {})
        with operation("session.commit"):
            self.db.commit()

        logger.info("Resume agent session resumed applied=%s", bool(result.get("applied")))
        return {
            "ok": True,
            "session_id": session_id,
            "applied": bool(result.get("applied")),
            "message": result["message"],
            "resume_content": latest_resume_content,
        }

    def replay_stream_events(
        self,
        *,
        session_id: str,
        user_id: int,
        after_sequence: int,
    ) -> list[ResumeStreamEvent]:
        """用于按 SSE cursor 回放指定 session 的公开流事件。"""
        store = AgentSessionStore(self.db)
        session = store.get_session(session_id)
        if not session or session.user_id != user_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session {session_id} 不存在",
            )
        with operation("session.replay", session_id):
            return [
                self._replay_payload(session_id, event)
                for event in store.list_stream_events(
                    session_id,
                    after_sequence=after_sequence,
                )
            ]

    @staticmethod
    def ensure_stream_supported(request: ResumeAgentStreamInput) -> None:
        """用于兼容旧字段并拒绝已迁移的面试入口。"""
        requested = (request.agent_type or "").strip().lower()
        if requested == "resume":
            return
        if requested in {"interview", "interviewer"} or request.is_interview:
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail="面试聊天入口已下线，请使用 /api/interviews 结构化面试链路。",
            )

    async def _stream_events_with_context(
        self,
        *,
        request: ResumeAgentStreamInput,
        session_id: str,
        confirmation_queue: Any,
    ) -> AsyncIterator[ResumeStreamEvent]:
        """用于在日志上下文中执行流式运行并把异常转成公开事件。"""
        with log_context(
            request_id=request.request_id,
            session_id=session_id,
            client_request_id=request.client_request_id,
        ):
            try:
                with operation("agent.run", session_id):
                    previous = await run_db(self.db, AgentSessionStore(self.db).conversation_locale, request.user_id, request.resume_id)
                    message = "" if request.client_request_id == "ai_first_analysis" else request.message
                    request = replace(
                        request, conversation_locale=conversation_language(message, previous, request.locale),
                    )
                    async for event in self._run_stream(
                        request=request,
                        session_id=session_id,
                        confirmation_queue=confirmation_queue,
                    ):
                        yield event
            except HTTPException as exc:
                key = {403: "forbidden", 404: "missing", 409: "conflict"}.get(exc.status_code, "unavailable")
                yield await run_db(self.db, self._record_stream_failure, session_id, notice(key, request.reply_locale))
            except Exception:
                logger.exception("Resume agent stream failed")
                yield await run_db(self.db, self._record_stream_failure, session_id, notice("unavailable", request.reply_locale))

    def _record_stream_failure(self, session_id: str, message: str) -> ResumeStreamEvent:
        """保留已提交的修改，让实时连接与回放读到同一条失败终帧。"""
        self.db.rollback()
        error = stream_error_event(message)
        store = AgentSessionStore(self.db)
        session = store.get_session(session_id)
        if not session:
            return error
        if session.status != "failed":
            store.update_status(session_id, "failed", failed_reason=message)
        return self._record_stream_event(store, session_id=session_id, event=error)

    async def _run_stream(
        self,
        *,
        request: ResumeAgentStreamInput,
        session_id: str,
        confirmation_queue: Any,
    ) -> AsyncIterator[ResumeStreamEvent]:
        """用于执行成功路径上的 Resume Agent 流式运行。"""
        preparing = perf_counter()
        resume_service = ResumeService(self.db)
        resume = await run_db(self.db, self._get_resume_for_user,
            resume_service,
            resume_id=request.resume_id,
            user_id=request.user_id,
        )
        revision = resume.revision
        persistence = ResumeAgentPersistence(resume_service)
        resume_content = persistence.load_resume_content(resume)
        original_resume = deepcopy(resume_content)
        store = AgentSessionStore(self.db)
        harness = ResumeAgentHarness(self.db, session_store=store)

        await run_db(self.db, self._create_session,
            harness,
            revision=revision,
            request=request,
            session_id=session_id,
        )
        self._prepare_ms = (perf_counter() - preparing) * 1000
        yield await self._publish(
            store,
            session_id=session_id,
            event=session_started_event(session_id, request.reply_locale),
        )

        latest_resume_content = None
        saved_content = original_resume
        confirmed = False
        async for event in self._run_harness_stream(
            harness=harness,
            resume_service=resume_service,
            request=request,
            session_id=session_id,
            resume_content=resume_content,
            confirmation_queue=confirmation_queue,
        ):
            if event.get("internal_only"):
                continue
            tool_event(event)
            confirmed |= bool(event.get("tool_confirmed"))
            latest_resume_content = self._latest_resume_content(
                event,
                latest_resume_content,
            )
            # A reload while the next decision is pending must see the accepted edit.
            confirmed_content = event.get("resume_content")
            if event.get("tool_confirmed") and isinstance(confirmed_content, dict):
                saving = perf_counter()
                snapshot = deepcopy(confirmed_content)
                next_revision = await run_db(self.db, persistence.persist_resume_if_changed,
                    owner_id=request.user_id,
                    revision=revision,
                    resume_id=request.resume_id,
                    latest_resume_content=snapshot,
                    original_resume=saved_content,
                )
                if next_revision != revision:
                    revision = next_revision
                    await run_db(self.db, self._commit_revision, store, session_id, revision)
                saved_content = latest_resume_content = snapshot
                self._save_ms += (perf_counter() - saving) * 1000
            yield await self._publish(
                store,
                session_id=session_id,
                event=event,
            )

        saving = perf_counter()
        next_revision = await run_db(self.db, persistence.persist_resume_if_changed,
            owner_id=request.user_id,
            revision=revision,
            resume_id=request.resume_id,
            latest_resume_content=latest_resume_content,
            original_resume=saved_content,
        )
        if next_revision != revision:
            revision = next_revision
            await run_db(self.db, self._commit_revision, store, session_id, revision)
        await run_db(self.db, persistence.sync_visibility_if_changed,
            resume=resume,
            resume_id=request.resume_id,
            request_visible=request.visible_modules,
            latest_resume_content=latest_resume_content,
        )
        if confirmed or request.client_request_id == "ai_first_analysis":
            await run_db(self.db, self._mark_progress, resume, revision, original_resume, confirmed, request)
        self._save_ms += (perf_counter() - saving) * 1000
        logger.debug("Resume agent stream completed")
        yield await self._publish(
            store,
            session_id=session_id,
            event=stream_done_event(resume_content=latest_resume_content),
        )

    def _mark_progress(self, resume: Any, revision: int, original: dict[str, Any],
                       confirmed: bool, request: ResumeAgentStreamInput) -> None:
        """只给实际生效的简历版本记录进度。"""
        from app.services.resume_progress import fingerprint
        self.db.refresh(resume)
        digest = fingerprint(resume.content or {})
        baseline = fingerprint(original)
        if confirmed and resume.revision == revision and digest != baseline:
            resume.applied_digest = digest
        if request.client_request_id == "ai_first_analysis":
            resume.analyzed_digest = baseline
        self.db.commit()

    async def _publish(self, store: AgentSessionStore, *, session_id: str,
                       event: ResumeStreamEvent) -> ResumeStreamEvent:
        """等待持久化完成后再交付游标，累计记录调度与提交耗时。"""
        started = perf_counter()
        result = await run_db(self.db, self._record_stream_event, store, session_id=session_id, event=event)
        self._blocks += 1
        self._write_ms += (perf_counter() - started) * 1000
        return result

    async def _run_harness_stream(
        self,
        *,
        harness: ResumeAgentHarness,
        resume_service: ResumeService,
        request: ResumeAgentStreamInput,
        session_id: str,
        resume_content: dict[str, Any],
        confirmation_queue: Any,
    ) -> AsyncIterator[ResumeStreamEvent]:
        """用于把应用层输入转换为 harness 的运行参数。"""
        conversation_history = (
            []
            if self._should_ignore_history_for_request(request.message)
            else request.chat_history
        )
        bind = self.db.get_bind()

        def list_posts(*args, **kwargs):
            """工具与事件消费者并发，不能共享写事务。"""
            with Session(bind) as reader:
                return ResumeService(reader).list_job_post_payloads(*args, **kwargs)

        def read_post(*args, **kwargs):
            """只在读取岗位正文时持有连接。"""
            with Session(bind) as reader:
                return ResumeService(reader).get_job_post_payload(*args, **kwargs)

        event_stream = harness.run_resume_stream(
            session_id=session_id,
            agent=self.agent_factory(),
            locale=request.reply_locale,
            user_message=request.agent_message(),
            resume_content=resume_content,
            conversation_history=conversation_history,
            confirmation_queue=confirmation_queue,
            allowed_sections=ResumeAgentPersistence(resume_service).allowed_sections(
                resume_content,
                visible_modules=request.visible_modules,
            ),
            event_callback=None,
            user_id=request.user_id,
            resume_id=request.resume_id,
            list_job_posts_reader=list_posts,
            read_job_post_reader=read_post,
            visible_modules=request.visible_modules,
        )
        async for event in event_stream:
            yield event

    def _commit_revision(self, store: AgentSessionStore, session_id: str, revision: int) -> None:
        """将连续确认的下一次基线与正文一同提交。"""
        session = store.get_session(session_id)
        assert session is not None
        session.metadata_json = {**(session.metadata_json or {}), "resume_revision": revision}
        with operation("resume.commit"):
            self.db.commit()

    @staticmethod
    def _create_session(
        harness: ResumeAgentHarness,
        *,
        revision: int,
        request: ResumeAgentStreamInput,
        session_id: str,
    ) -> None:
        """用于创建持久化 session 并记录首条用户消息。"""
        harness.create_resume_session(
            conversation_locale=request.reply_locale,
            revision=revision,
            session_id=session_id,
            user_id=request.user_id,
            resume_id=request.resume_id,
            user_message=request.message,
            visible_modules=request.visible_modules,
        )

    @staticmethod
    def _ensure_resume_session_access(
        session: Any,
        *,
        session_id: str,
        user_id: int,
    ) -> None:
        """用于校验恢复请求是否可以访问目标简历优化 session。"""
        if not session or session.user_id != user_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session {session_id} 不存在",
            )
        if session.task_type != "resume_optimization":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="当前 session 不是简历优化任务",
            )
        if session.resume_id is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="当前 session 未关联简历",
            )

    @staticmethod
    def _resume_id_from_session(session: Any, *, session_id: str) -> int:
        """用于在恢复 session 前把 resume_id 收窄成整数。"""
        resume_id = getattr(session, "resume_id", None)
        if isinstance(resume_id, int):
            return resume_id
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Session {session_id} 未关联有效简历",
        )

    @staticmethod
    def _should_ignore_history_for_request(message: str) -> bool:
        """用于识别应直接基于当前简历回答的问题。"""
        normalized = (message or "").strip()
        return any(keyword in normalized for keyword in _RESUME_SNAPSHOT_KEYWORDS)

    @staticmethod
    def _get_resume_for_user(
        resume_service: ResumeService,
        *,
        resume_id: int,
        user_id: int,
    ):
        """用于统一读取并校验当前用户可访问的简历。"""
        resume = resume_service.get_by_id(resume_id)
        if not resume:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="简历不存在",
            )
        if resume.owner_id != user_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="没有权限访问此简历",
            )
        return resume

    @staticmethod
    def _latest_resume_content(
        event: ResumeStreamEvent,
        current: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """用于从流事件中提取最新的简历内容快照。"""
        resume_content = event.get("resume_content")
        if isinstance(resume_content, dict):
            return resume_content
        return current

    @staticmethod
    def _record_stream_event(
        store: AgentSessionStore,
        *,
        session_id: str,
        event: ResumeStreamEvent,
    ) -> ResumeStreamEvent:
        """用于给公开 SSE 事件分配 cursor 并写入事件日志。"""
        payload = dict(event)
        stored = store.append_stream_event(session_id=session_id, payload=payload)
        payload["event_id"] = f"{session_id}:{stored.sequence}"
        return cast(ResumeStreamEvent, payload)

    @staticmethod
    def _replay_payload(session_id: str, event: Any) -> ResumeStreamEvent:
        """用于把持久化事件转换成可公开回放的 SSE payload。"""
        payload = event.payload if isinstance(event.payload, dict) else {}
        replay_payload = dict(payload)
        replay_payload.pop("log_context", None)
        replay_payload["event_id"] = f"{session_id}:{event.sequence}"
        return cast(ResumeStreamEvent, replay_payload)


__all__ = ["ResumeAgentRunOrchestrator", "ResumeAgentStreamInput"]

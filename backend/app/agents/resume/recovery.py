"""用于承接暂停后可恢复的简历 Agent 会话。"""

from __future__ import annotations

from typing import Any

from app.agents.resume.agent import ResumeAgent
from app.agents.resume.language import notice
from app.state.store import AgentSessionStore
from app.types.stream import stream_error_event


def recover_resume_session(
    *,
    session_store: AgentSessionStore,
    session_id: str,
    resume_content: dict[str, Any],
    allowed_sections: set[str],
) -> dict[str, Any]:
    """用于根据已持久化事件恢复一次待确认的简历工具执行。"""
    session = session_store.get_session(session_id)
    if not session:
        return {
            "success": False,
            "message": f"Session {session_id} 不存在",
            "resume_content": resume_content,
        }
    locale = (session.metadata_json or {}).get("conversation_locale", "zh")
    if session.status != "paused":
        return {
            "success": False,
            "message": notice("paused", locale),
            "resume_content": resume_content,
        }

    pending_event = session_store.get_latest_event(
        session_id,
        event_type="tool_call_previewed",
    )
    confirmation_event = session_store.get_latest_event(session_id)
    if (
        not pending_event
        or not isinstance(pending_event.payload, dict)
        or not confirmation_event
        or confirmation_event.event_type
        not in {"tool_call_confirmed", "tool_call_rejected"}
        or not isinstance(confirmation_event.payload, dict)
    ):
        return {
            "success": False,
            "message": notice("missing_decision", locale),
            "resume_content": resume_content,
        }

    call_id = pending_event.payload.get("call_id")
    if not isinstance(call_id, str) or confirmation_event.payload.get("call_id") != call_id:
        return {
            "success": False,
            "message": notice("mismatch", locale),
            "resume_content": resume_content,
        }

    rejected = confirmation_event.event_type == "tool_call_rejected"
    tool_call = {} if rejected else pending_event.payload.get("tool_call")
    if not isinstance(tool_call, dict):
        return {"success": False, "message": notice("no_tool", locale), "resume_content": resume_content}

    if not session_store.claim_step(session, call_id, "paused", "running"):
        return {"success": False, "message": notice("paused", locale), "resume_content": resume_content}

    if rejected:
        session_store.update_status(
            session_id,
            "completed",
            clear_current_step=True,
        )
        session_store.append_event(
            session_id=session_id,
            event_type="session_completed",
            source="system",
            payload={"resumed": True, "applied": False},
        )
        return {
            "success": True,
            "applied": False,
            "message": notice("cancelled", locale),
            "resume_content": resume_content,
        }

    agent = ResumeAgent()
    context = {"resume_content": resume_content, "allowed_sections": allowed_sections, "locale": locale}
    try:
        with session_store.db.begin_nested():
            tool_result = agent._run_tool(tool_call, context)
    except TimeoutError:
        message = notice("recovery_timeout", locale)
        session_store.append_event(
            session_id=session_id, event_type="tool_call_failed", source="resume_agent",
            payload={"call_id": call_id, "resumed": True, "reason": "recovery_timeout"},
        )
        session_store.update_status(session_id, "failed", failed_reason="recovery_timeout", clear_current_step=True)
        session_store.append_event(
            session_id=session_id, event_type="session_failed", source="system",
            payload={"error": "recovery_timeout"},
        )
        session_store.append_stream_event(session_id=session_id, payload=dict(stream_error_event(message)))
        return {"success": False, "message": message, "timed_out": True}

    result_payload = tool_result.get("result")
    if isinstance(result_payload, dict) and result_payload.get("success") is False:
        session_store.append_event(
            session_id=session_id,
            event_type="tool_call_failed",
            source="resume_agent",
            payload={
                "call_id": call_id,
                "tool_name": tool_result.get("tool_name"),
                "result": result_payload,
                "resumed": True,
            },
        )
        session_store.update_status(
            session_id,
            "failed",
            failed_reason=tool_result.get("display_message"),
        )
        return {
            "success": False,
            "message": notice("failed", locale),
            "resume_content": resume_content,
            "tool_result": tool_result,
        }

    session_store.append_event(
        session_id=session_id,
        event_type="tool_call_finished",
        source="resume_agent",
        payload={
            "call_id": call_id,
            "tool_name": tool_result.get("tool_name"),
            "result": result_payload,
            "resumed": True,
        },
    )
    session_store.append_event(
        session_id=session_id,
        event_type="checkpoint_saved",
        source="resume_agent",
        payload={"resume_content": resume_content, "resumed": True},
    )
    session_store.update_status(
        session_id,
        "completed",
        clear_current_step=True,
    )
    session_store.append_event(
        session_id=session_id,
        event_type="session_completed",
        source="system",
        payload={"resumed": True, "applied": True},
    )
    return {
        "success": True,
        "applied": True,
        "message": notice("applied", locale),
        "resume_content": resume_content,
        "tool_result": tool_result,
    }


__all__ = ["recover_resume_session"]

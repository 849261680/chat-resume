"""实时语音面试 session API。"""

from __future__ import annotations

import json

from typing import Any, Dict, List, NoReturn, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.entrypoints.http.deps import get_current_user
from app.infra.database import get_db
from app.services.errors import (
    ServiceError,
    ServiceNotFoundError,
    ServicePermissionError,
    ServiceValidationError,
)
from app.services.interview.report_contract import ReportGenerationError
from app.services.interview.report_service import (
    InterviewReportProgressEvent,
    generate_interview_report,
    stream_interview_report,
)
from app.services.interview.serializer import serialize_session
from app.services.interview.session_service import (
    create_interview_session,
    delete_interview_session,
    end_interview_session,
    get_session_for_user,
    list_interview_sessions,
    record_voice_interview_message,
    retry_interview_session,
)

router = APIRouter()


class InterviewCreateRequest(BaseModel):
    """用于承载创建实时语音面试 session 的请求参数。"""

    resume_id: int
    target_title: str = ""
    target_company: str = ""
    jd_text: str = ""
    interview_type: str = "general"
    difficulty: str = "medium"
    language: str = "zh-CN"
    mode: str = "practice"


class InterviewActionResponse(BaseModel):
    """用于统一返回面试动作后的最新 session 结果。"""

    session: Dict[str, Any]
    message: Optional[str] = None
    evaluation: Optional[str] = None
    next_action: Optional[str] = None


class InterviewMessageRecordRequest(BaseModel):
    """用于持久化实时语音面试中已经展示的最终文本。"""

    role: str
    text: str


def _raise_service_http_error(exc: ServiceError) -> NoReturn:
    """用于抛出服务HTTP错误。"""
    if isinstance(exc, ReportGenerationError):
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if isinstance(exc, ServicePermissionError):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
        ) from exc
    if isinstance(exc, ServiceNotFoundError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    if isinstance(exc, ServiceValidationError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
    ) from exc


def _report_stream_payload(event: InterviewReportProgressEvent) -> dict[str, Any]:
    """把报告生成阶段事件转换为前端 SSE 载荷。"""
    payload: dict[str, Any] = {
        "event_type": event.event_type,
        "phase": event.phase,
        "label": event.label,
        "status": event.status,
        "progress": event.progress,
    }
    if event.result is not None:
        payload["done"] = True
        payload["generated"] = event.result.generated
        payload["next_action"] = (
            "report" if event.result.generated else "report_skipped"
        )
        payload["session"] = serialize_session(event.result.session)
    return payload


def _format_sse_event(payload: dict[str, Any]) -> str:
    """把报告进度载荷格式化为 SSE 文本块。"""
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


@router.post("/", response_model=InterviewActionResponse)
def create_interview(
    request: InterviewCreateRequest,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """用于创建一场新的实时语音面试。"""
    try:
        session = create_interview_session(
            db=db,
            user_id=current_user["id"],
            resume_id=request.resume_id,
            target_title=request.target_title,
            target_company=request.target_company,
            jd_text=request.jd_text,
            interview_type=request.interview_type,
            difficulty=request.difficulty,
            language=request.language,
            mode=request.mode,
        )
    except ServiceError as exc:
        _raise_service_http_error(exc)
    return InterviewActionResponse(
        session=serialize_session(session), next_action="voice"
    )


@router.get("/", response_model=List[Dict[str, Any]])
def list_interviews(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """用于返回当前用户的面试 session 列表。"""
    return list_interview_sessions(db=db, user_id=current_user["id"])


@router.post("/{session_id}/retry", response_model=InterviewActionResponse)
def retry_interview(
    session_id: int,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """用于基于历史面试创建一场新的实时语音面试。"""
    try:
        session = retry_interview_session(
            db=db,
            user_id=current_user["id"],
            session_id=session_id,
        )
    except ServiceError as exc:
        _raise_service_http_error(exc)
    return InterviewActionResponse(
        session=serialize_session(session), next_action="voice"
    )


@router.get("/{session_id}", response_model=InterviewActionResponse)
def get_interview(
    session_id: int,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """用于返回单场面试的完整状态。"""
    try:
        session = get_session_for_user(db, session_id, current_user["id"])
    except ServiceError as exc:
        _raise_service_http_error(exc)
    return InterviewActionResponse(session=serialize_session(session))


@router.post("/{session_id}/messages", response_model=InterviewActionResponse)
def record_interview_message(
    session_id: int,
    request: InterviewMessageRecordRequest,
    minimal: bool = False,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """补发的语音只需收据，旧客户端仍可请求完整面试。"""
    try:
        record_voice_interview_message(
            db=db, session_id=session_id, user_id=current_user["id"], role=request.role, text=request.text,
        )
        if minimal:
            return Response(status_code=204)
        session = get_session_for_user(db, session_id, current_user["id"])
    except ServiceError as exc:
        _raise_service_http_error(exc)
    return InterviewActionResponse(session=serialize_session(session))


@router.delete("/{session_id}", response_model=Dict[str, str])
def delete_interview(
    session_id: int,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """用于删除当前用户的一场面试记录及其关联轮次。"""
    try:
        delete_interview_session(
            db=db, user_id=current_user["id"], session_id=session_id
        )
    except ServiceError as exc:
        _raise_service_http_error(exc)
    return {"message": "Interview session deleted"}


@router.post("/{session_id}/end", response_model=InterviewActionResponse)
def end_interview(
    session_id: int,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """用于让用户主动结束当前面试。"""
    try:
        session = end_interview_session(
            db=db, user_id=current_user["id"], session_id=session_id
        )
    except ServiceError as exc:
        _raise_service_http_error(exc)
    return InterviewActionResponse(
        session=serialize_session(session), next_action="completed"
    )


@router.post("/{session_id}/report", response_model=InterviewActionResponse)
async def create_interview_report(
    session_id: int,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """用于为已完成面试生成评估报告。"""
    try:
        result = await generate_interview_report(
            db=db, user_id=current_user["id"], session_id=session_id
        )
    except ServiceError as exc:
        _raise_service_http_error(exc)
    return InterviewActionResponse(
        session=serialize_session(result.session),
        next_action="report" if result.generated else "report_skipped",
    )

@router.post("/{session_id}/report/stream")
async def create_interview_report_stream(
    session_id: int,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """用于以 SSE 方式生成面试报告并推送真实阶段。"""

    async def generate_stream():
        """生成报告阶段 SSE 响应。"""
        try:
            async for event in stream_interview_report(
                db=db, user_id=current_user["id"], session_id=session_id
            ):
                yield _format_sse_event(_report_stream_payload(event))
        except Exception as exc:
            yield _format_sse_event(
                {
                    "event_type": "error",
                    "done": True,
                    "message": str(exc),
                }
            )

    return StreamingResponse(
        generate_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Headers": "*",
        },
    )

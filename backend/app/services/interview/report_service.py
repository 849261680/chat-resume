"""面试评估报告生成服务。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
import json
import logging
from dataclasses import dataclass
from threading import Lock as ThreadLock
from concurrent.futures import Future
from time import perf_counter
from typing import Any

from sqlalchemy.orm import Session

from app.infra.database import run_db
from app.models import InterviewSession, InterviewTurn
from app.services.errors import ServiceError, ServiceNotFoundError, ServiceValidationError
from app.services.interview.report_contract import (
    ReportGenerationError, is_english, is_placeholder, usable_report,
)
from app.services.interview.session_service import get_session_for_user
from app.services.llm import ChatService

logger = logging.getLogger(__name__)

_REPORT_LOCKS: dict[int, Future[None]] = {}
_REPORT_LOCKS_GUARD = ThreadLock()


@dataclass
class InterviewReportResult:
    """用于承载报告生成后的 session 和动作状态。"""

    session: InterviewSession
    generated: bool


@dataclass(frozen=True)
class InterviewReportProgressEvent:
    """用于承载报告生成 SSE 阶段状态。"""

    event_type: str
    phase: str
    label: str
    status: str
    progress: int
    result: InterviewReportResult | None = None


async def generate_interview_report(
    *, db: Session, user_id: int, session_id: int
) -> InterviewReportResult:
    """为已完成面试生成结构化评估报告。"""
    result: InterviewReportResult | None = None
    async for event in stream_interview_report(
        db=db, user_id=user_id, session_id=session_id
    ):
        if event.result is not None:
            result = event.result
    if result is None:
        raise ServiceError("Interview report generation ended without result")
    return result


async def stream_interview_report(
    *, db: Session, user_id: int, session_id: int
) -> AsyncGenerator[InterviewReportProgressEvent, None]:
    """按真实后端步骤生成面试报告并产出进度事件。"""
    started_at = perf_counter()
    logger.info(
        "interview_report.requested",
        extra={"session_id": session_id, "user_id": user_id},
    )
    session = await run_db(db, _report_header, db, session_id, user_id)
    language = session.language
    try:
        yield _report_phase(language, "validate_session", "running", 5)
        if session.status != "completed":
            logger.warning(
                "interview_report.invalid_status",
                extra={
                    "session_id": session_id,
                    "user_id": user_id,
                    "interview_status": session.status,
                },
            )
            raise ServiceValidationError(
                "Interview must be completed before generating report"
                if is_english(session.language) else "请先完成面试，再生成报告。"
            )
        yield _report_phase(session.language, "validate_session", "completed", 12)
        async with _report_lock(session_id):
            session = await run_db(db, _snapshot, db, session_id, user_id)
            if session.status != "completed":
                raise _generation_error(language)
            if usable_report(session.report_data, session.language):
                yield _cached_report_event(session, session_id, user_id)
                return

            async for event in _stream_new_report_generation(
                db=db,
                session=session,
                user_id=user_id,
                session_id=session_id,
                started_at=started_at,
            ):
                yield event
    except (ServiceValidationError, ReportGenerationError):
        raise
    except Exception as exc:
        logger.exception(
            "interview_report.failed",
            extra={
                "session_id": session_id,
                "user_id": user_id,
                "elapsed_ms": _elapsed_ms(started_at),
            },
        )
        raise _generation_error(language) from exc


def _report_header(db: Session, session_id: int, user_id: int):
    """验证身份与状态只需两列，不预加载任何问答。"""
    try:
        header = db.query(InterviewSession.status, InterviewSession.language).filter_by(
            id=session_id, user_id=user_id
        ).first()
        if not header:
            raise ServiceNotFoundError("Interview session not found")
        return header
    finally:
        db.close()


def _snapshot(db: Session, session_id: int, user_id: int) -> InterviewSession:
    """读取完整问答快照，推理和客户端等待期间不持有事务。"""
    try:
        return get_session_for_user(db, session_id, user_id)
    finally:
        db.close()


@asynccontextmanager
async def _report_lock(session_id: int) -> AsyncIterator[None]:
    """等待现有请求完成，取消等待不影响正在生成的请求。"""
    while True:
        with _REPORT_LOCKS_GUARD:
            task = _thread_report_lock(session_id)
            if not task.running():
                task.set_running_or_notify_cancel()
                break
        await asyncio.shield(asyncio.wrap_future(task))
    try:
        yield
    finally:
        with _REPORT_LOCKS_GUARD:
            _REPORT_LOCKS.pop(session_id)
        task.set_result(None)


def _thread_report_lock(session_id: int) -> Future[None]:
    """在注册表锁内获取当前任务。"""
    if session_id not in _REPORT_LOCKS:
        _REPORT_LOCKS[session_id] = Future()
    return _REPORT_LOCKS[session_id]


async def _stream_new_report_generation(
    *,
    db: Session,
    session: InterviewSession,
    user_id: int,
    session_id: int,
    started_at: float,
) -> AsyncGenerator[InterviewReportProgressEvent, None]:
    """生成新的面试报告并逐步产出进度事件。"""
    yield _report_phase(session.language, "load_turns", "running", 18)
    turns = [turn for turn in session.turns if turn.answer is not None]
    logger.info(
        "interview_report.turns_loaded",
        extra={
            "session_id": session_id,
            "user_id": user_id,
            "turn_count": len(turns),
        },
    )
    yield _report_phase(session.language, "load_turns", "completed", 28)
    if not turns:
        logger.info(
            "interview_report.skipped",
            extra={
                "session_id": session_id,
                "user_id": user_id,
                "reason": "no_answered_turns",
                "elapsed_ms": _elapsed_ms(started_at),
            },
        )
        yield _report_phase(
            session.language,
            "done",
            "skipped",
            100,
            label="No answers to review" if is_english(session.language) else "没有可复盘回答",
            result=InterviewReportResult(session=session, generated=False),
        )
        return

    yield _report_phase(session.language, "request_llm", "running", 36)
    response = await _request_report_response(session, turns)
    yield _report_phase(session.language, "request_llm", "completed", 68)

    yield _report_phase(session.language, "parse_report", "running", 74)
    report = _parse_report_response(response, session.language)
    public_report = _public_report(report)
    turn_evaluation_count = len(report.get("turn_evaluations", []))
    logger.info(
        "interview_report.parsed",
        extra={
            "session_id": session_id,
            "user_id": user_id,
            "strength_count": len(public_report["strengths"]),
            "dimension_count": len(public_report["dimensions"]),
            "turn_evaluation_count": turn_evaluation_count,
        },
    )
    yield _report_phase(session.language, "parse_report", "completed", 84)

    yield _report_phase(session.language, "save_report", "running", 90)
    session, turn_evaluation_count = await run_db(
        db, _save_report, db, session, turns, report, public_report
    )
    logger.info(
        "interview_report.saved",
        extra={
            "session_id": session_id,
            "user_id": user_id,
            "turn_evaluation_count": turn_evaluation_count,
            "elapsed_ms": _elapsed_ms(started_at),
        },
    )
    yield _report_phase(session.language, "save_report", "completed", 100)
    yield _report_phase(
        session.language,
        "done",
        "completed",
        100,
        label="Report generated" if is_english(session.language) else "报告已生成",
        result=InterviewReportResult(session=session, generated=True),
    )


def _cached_report_event(
    session: InterviewSession, session_id: int, user_id: int
) -> InterviewReportProgressEvent:
    """构造已有报告的完成事件。"""
    logger.info(
        "interview_report.cached",
        extra={"session_id": session_id, "user_id": user_id},
    )
    return _report_phase(
        session.language,
        "done",
        "completed",
        100,
        label="Report already available" if is_english(session.language) else "报告已存在",
        result=InterviewReportResult(session=session, generated=True),
    )


_PHASE_LABELS = {
    "validate_session": ("校验面试状态", "Check interview status"),
    "load_turns": ("读取面试回答", "Read answers"),
    "request_llm": ("调用 AI 生成报告", "Generate report"),
    "parse_report": ("解析报告结构", "Validate report"),
    "save_report": ("保存报告结果", "Save report"),
}


def _report_phase(
    language: str,
    phase: str,
    status: str,
    progress: int,
    *,
    label: str | None = None,
    result: InterviewReportResult | None = None,
) -> InterviewReportProgressEvent:
    """构造报告生成阶段事件。"""
    return InterviewReportProgressEvent(
        event_type="done" if result is not None else "phase",
        phase=phase,
        label=label or _PHASE_LABELS[phase][1 if is_english(language) else 0],
        status=status,
        progress=progress,
        result=result,
    )


def _save_report(db: Session, snapshot: InterviewSession, turns: list[InterviewTurn],
                 report: dict[str, Any], public_report: dict[str, Any]) -> tuple[InterviewSession, int]:
    """短事务内重新验证所有权、状态和快照，避免过期报告覆盖新结果。"""
    try:
        current = db.query(InterviewSession).filter_by(
            id=snapshot.id, user_id=snapshot.user_id
        ).with_for_update().one()
        if usable_report(current.report_data, current.language):
            return current, 0
        answers = [turn for turn in current.turns if turn.answer is not None]
        if current.status != "completed" or _report_prompt_payload(current, answers) != _report_prompt_payload(snapshot, turns):
            raise _generation_error(snapshot.language)
        count = _apply_turn_evaluations(answers, report)
        current.report_data = public_report
        db.flush()
        db.expunge_all()
        db.commit()
        return current, count
    finally:
        db.close()


async def _request_report_response(
    session: InterviewSession, turns: list[InterviewTurn]
) -> dict[str, Any]:
    """调用 LLM 生成面试报告原始响应。"""
    payload = _report_prompt_payload(session, turns)
    prompt_chars = len(json.dumps(payload, ensure_ascii=False))
    llm_started_at = perf_counter()
    try:
        async with ChatService() as chat_service:
            logger.info(
                "interview_report.llm.started",
                extra={
                    "session_id": session.id,
                    "model": getattr(chat_service, "model", "unknown"),
                    "turn_count": len(turns),
                    "prompt_chars": prompt_chars,
                },
            )
            response = await chat_service.chat_completion(
                messages=[
                    {
                        "role": "user",
                        "content": json.dumps(payload, ensure_ascii=False),
                    }
                ],
                temperature=0.2,
                max_tokens=4500,
                system_prompt=_EN_REPORT_PROMPT if is_english(session.language) else _REPORT_SYSTEM_PROMPT,
            )
    except Exception as exc:
        raise _generation_error(session.language) from exc

    response_chars = len(_response_content(response))
    logger.info(
        "interview_report.llm.completed",
        extra={
            "session_id": session.id,
            "turn_count": len(turns),
            "elapsed_ms": _elapsed_ms(llm_started_at),
            "response_chars": response_chars,
        },
    )
    return response


def _report_prompt_payload(
    session: InterviewSession, turns: list[InterviewTurn]
) -> dict[str, Any]:
    """构造面试报告生成所需的输入上下文。"""
    return {
        "target_title": session.target_title or "",
        "target_company": session.target_company or "",
        "jd_text": session.jd_text or "",
        "language": session.language,
        "turns": [
            {
                "turn_index": turn.turn_index,
                "question_type": turn.question_type,
                "intent": turn.intent or "",
                "expected_points": turn.expected_points or [],
                "question": turn.question,
                "answer": turn.answer or "",
            }
            for turn in turns
        ],
    }


def _generation_error(language: str) -> ReportGenerationError:
    """只向客户端返回可重试提示，不暴露模型原文或供应商错误。"""
    return ReportGenerationError(
        "Report generation failed. No assessment was made. Please retry."
        if is_english(language) else "报告生成失败，尚未评估，请重试。"
    )


def _parse_report_response(response: dict[str, Any], language: str) -> dict[str, Any]:
    """拒绝异常结束、截断和缺失评估内容的响应。"""
    choice = _first_choice(response)
    content = _response_content(response)
    if choice.get("finish_reason", "stop") != "stop" or choice.get("error") or not content.strip():
        raise _generation_error(language)
    try:
        parsed = json.loads(_extract_json_object(content))
    except json.JSONDecodeError as exc:
        logger.warning("interview_report.invalid_json", extra={"response_chars": len(content)})
        raise _generation_error(language) from exc
    if not isinstance(parsed, dict) or not usable_report(parsed, language, cached=False):
        raise _generation_error(language)
    for key in ("dimensions", "turn_evaluations"):
        items = parsed.get(key, [])
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise _generation_error(language)
    for dimension in parsed.get("dimensions", []):
        score = dimension.get("score")
        if score is not None and (type(score) is not int or not 1 <= score <= 5):
            raise _generation_error(language)
    return parsed


def _extract_json_object(content: str) -> str:
    """只剥离代码围栏，禁止从截断的外层对象提取局部 JSON。"""
    stripped = content.strip()
    if stripped.startswith("```"):
        stripped = stripped.strip("`")
        stripped = stripped.removeprefix("json").strip()
    return stripped


def _apply_turn_evaluations(
    turns: list[InterviewTurn], report: dict[str, Any]
) -> int:
    """把报告中的逐题点评写回对应 turn。"""
    for turn in turns:
        if is_placeholder(turn.evaluation):
            turn.evaluation = None
    by_index = {turn.turn_index: turn for turn in turns}
    applied_count = 0
    for item in _list_of_dicts(report.get("turn_evaluations")):
        turn_index = item.get("turn_index")
        if not isinstance(turn_index, int) or turn_index not in by_index:
            continue
        by_index[turn_index].evaluation = {
            "summary": _as_text(item.get("summary")),
            "gaps": _string_list(item.get("gaps")),
            "evidence": _string_list(item.get("evidence")),
            "advice": _as_text(item.get("advice")),
        }
        applied_count += 1
    return applied_count


def _public_report(report: dict[str, Any]) -> dict[str, Any]:
    """整理前端可展示的报告字段。"""
    return {
        "summary": _as_text(report.get("summary")),
        "candidate_verdict": _candidate_verdict(report.get("candidate_verdict")),
        "job_match": _job_match(report.get("job_match")),
        "strengths": _string_list(report.get("strengths")),
        "weaknesses": _string_list(report.get("weaknesses")),
        "interviewer_risks": _string_list(report.get("interviewer_risks")),
        "next_training_plan": _string_list(report.get("next_training_plan")),
        "resume_feedback": _string_list(report.get("resume_feedback")),
        "answer_rewrites": _answer_rewrites(report.get("answer_rewrites")),
        "dimensions": _dimensions(report.get("dimensions")),
        "interviewer_evaluation": _interviewer_evaluation(report.get("interviewer_evaluation")),
        "learning_plan": _learning_plan(report.get("learning_plan")),
    }


def _learning_plan(value: Any) -> dict[str, Any]:
    """标准化学习规划字段。"""
    empty: dict[str, Any] = {"learning_priorities": [], "improvement_roadmap": []}
    if not isinstance(value, dict):
        return empty
    priorities = [
        {"topic": _as_text(item.get("topic")), "level": _as_text(item.get("level"))}
        for item in _list_of_dicts(value.get("learning_priorities"))
        if _as_text(item.get("topic"))
    ]
    roadmap = [
        {
            "phase": _as_text(item.get("phase")),
            "timeframe": _as_text(item.get("timeframe")),
            "items": _string_list(item.get("items")),
        }
        for item in _list_of_dicts(value.get("improvement_roadmap"))
        if _as_text(item.get("phase"))
    ]
    return {"learning_priorities": priorities, "improvement_roadmap": roadmap}


def _interviewer_evaluation(value: Any) -> dict[str, Any]:
    """标准化面试官综合评价字段。"""
    if not isinstance(value, dict):
        return {"overall": "", "key_observations": [], "core_recommendations": []}
    return {
        "overall": _as_text(value.get("overall")),
        "key_observations": _string_list(value.get("key_observations")),
        "core_recommendations": _string_list(value.get("core_recommendations")),
    }


def _dimensions(value: Any) -> list[dict[str, Any]]:
    """标准化报告维度列表。"""
    return [
        {
            "title": _as_text(item.get("title")),
            "score": _bounded_score(item.get("score")),
            "assessment": _as_text(item.get("assessment")),
            "evidence": _as_text(item.get("evidence")),
            "advice": _as_text(item.get("advice")),
        }
        for item in _list_of_dicts(value)
    ]


def _candidate_verdict(value: Any) -> dict[str, str]:
    """标准化候选人推进结论。"""
    if not isinstance(value, dict):
        return {"level": "", "label": "", "reason": ""}
    return {
        "level": _as_text(value.get("level")),
        "label": _as_text(value.get("label")),
        "reason": _as_text(value.get("reason")),
    }


def _job_match(value: Any) -> dict[str, Any]:
    """标准化岗位匹配判断。"""
    if not isinstance(value, dict):
        return {
            "target_title": "",
            "target_company": "",
            "required_capabilities": [],
            "covered_capabilities": [],
            "missing_capabilities": [],
            "interviewer_concerns": [],
            "likely_followups": [],
        }
    return {
        "target_title": _as_text(value.get("target_title")),
        "target_company": _as_text(value.get("target_company")),
        "required_capabilities": _string_list(value.get("required_capabilities")),
        "covered_capabilities": _string_list(value.get("covered_capabilities")),
        "missing_capabilities": _string_list(value.get("missing_capabilities")),
        "interviewer_concerns": _string_list(value.get("interviewer_concerns")),
        "likely_followups": _string_list(value.get("likely_followups")),
    }


def _answer_rewrites(value: Any) -> list[dict[str, Any]]:
    """标准化可直接复述的示范回答。"""
    rewrites: list[dict[str, Any]] = []
    for item in _list_of_dicts(value):
        rewrites.append(
            {
                "turn_index": _turn_index(item.get("turn_index")),
                "original_problem": _as_text(item.get("original_problem")),
                "recommended_answer": _as_text(item.get("recommended_answer")),
                "why_better": _as_text(item.get("why_better")),
            }
        )
    return rewrites


def _bounded_score(value: Any) -> int:
    """标准化 1 到 5 分的维度评分。"""
    return value if type(value) is int and 1 <= value <= 5 else 0


def _turn_index(value: Any) -> int | None:
    """标准化逐题关联的 turn_index。"""
    return value if isinstance(value, int) and value >= 0 else None


def _list_of_dicts(value: Any) -> list[dict[str, Any]]:
    """过滤出字典列表。"""
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _string_list(value: Any) -> list[str]:
    """标准化字符串列表。"""
    if not isinstance(value, list):
        return []
    return [text for text in (_as_text(item) for item in value) if text]


def _as_text(value: Any) -> str:
    """把任意值转为去空白字符串。"""
    return value.strip() if isinstance(value, str) else ""


def _first_choice(response: dict[str, Any]) -> dict[str, Any]:
    """安全读取第一条模型结果。"""
    choices = response.get("choices") if isinstance(response, dict) else None
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        return choices[0]
    return {}


def _response_content(response: dict[str, Any]) -> str:
    """提取正文，异常信封统一按空响应处理。"""
    message = _first_choice(response).get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return content if isinstance(content, str) else ""


def _elapsed_ms(started_at: float) -> float:
    """计算从指定时间点开始的毫秒耗时。"""
    return round((perf_counter() - started_at) * 1000, 2)


_REPORT_SYSTEM_PROMPT = """
你是严谨、直接、以行动为导向的中文面试教练。即使简历、岗位或回答是英文，也用中文撰写所有点评，保留专名和原文引用。报告目标不是打分，而是告诉用户下一次面试最该改哪几件事。
请从面试官视角判断候选人是否像目标岗位需要的人，并基于原始回答证据给出可执行建议。
请只返回 JSON，不要 Markdown。
JSON 字段必须包含：
- summary: 一句话结论，说明当前更像”可推进 / 边缘 / 风险较高”的哪一种
- candidate_verdict: 对象，包含 level/label/reason。level 可用 strong/borderline/risky
- job_match: 对象，包含 target_title/target_company/required_capabilities/covered_capabilities/missing_capabilities/interviewer_concerns/likely_followups
- strengths: 至少 3 条优势
- weaknesses: 至少 1 条改进点
- interviewer_risks: 至少 1 条面试官可能犹豫或追问的风险点
- next_training_plan: 至少 3 条训练建议
- resume_feedback: 至少 1 条简历反馈
- answer_rewrites: 数组，每项包含 turn_index/original_problem/recommended_answer/why_better。至少为最弱的 1 道题生成可直接复述的推荐回答
- dimensions: 数组，每项包含 title/score（1 到 5 的整数）/assessment/evidence/advice。维度建议覆盖岗位相关度、技术深度、项目表达清晰度、证据/量化结果、沟通结构
- turn_evaluations: 数组，每项包含 turn_index/summary/gaps/evidence/advice
- interviewer_evaluation: 对象，包含：
  - overall: 3~5 句话的面试官总体评价，从面试官视角客观描述候选人整体表现
  - key_observations: 至少 4 条关键观察，描述候选人在面试中表现出的具体行为或模式（正负均可）
  - core_recommendations: 至少 4 条核心建议，给出候选人在下次面试或日常准备中最应该做的具体行动
- learning_plan: 对象，包含：
  - learning_priorities: 数组，每项包含 topic（技能/主题名称，简短，4-8字）和 level（”高”/”中”/”低”）。按优先级排序，至少 4 项
  - improvement_roadmap: 数组，固定 3 项（立即行动/短期目标/中期规划），每项包含：
    - phase: 固定为”立即行动”/”短期目标”/”中期规划”之一
    - timeframe: 时间范围，如”1-2周”/”1个月”/”2-3个月”
    - items: 该阶段具体可操作的任务，至少 3 条，每条20-60字，聚焦在候选人当前最弱的地方
所有判断必须基于输入中的 JD、问题和候选人回答。没有证据就写”未证明”，不要编造不存在的事实。
建议要具体到下次怎么说、怎么练、简历怎么补，不要写泛泛鼓励。
输出必须是一个紧凑 JSON 对象，不要代码块，不要解释文字，不要在字符串里使用未转义的双引号。
""".strip()

_EN_REPORT_PROMPT = """
You are an interview coach. Write all feedback in English, even for non-English input.
Use only the supplied JD, questions and answers. Say "not demonstrated" for missing
evidence. Give concise, actionable advice. Return one compact JSON object only:
- summary: one sentence
- candidate_verdict: level (strong/borderline/risky), label, reason
- job_match: target_title, target_company, required_capabilities, covered_capabilities,
  missing_capabilities, interviewer_concerns, likely_followups
- strengths (3+), weaknesses (1+), interviewer_risks (1+), next_training_plan (3+),
  resume_feedback (1+): arrays of strings
- answer_rewrites: for the weakest answer include turn_index, original_problem,
  recommended_answer and why_better
- dimensions: array of title, score (integer 1-5), assessment, evidence, advice
- turn_evaluations: array of turn_index, summary, gaps[], evidence[], advice
- interviewer_evaluation: overall (3-5 sentences), key_observations[] and
  core_recommendations[] (at least four each)
- learning_plan: learning_priorities (4+ objects with topic and level High/Medium/Low)
  and improvement_roadmap (Immediate, Short term, Medium term, each with phase,
  timeframe and items containing at least three specific actions).
""".strip()

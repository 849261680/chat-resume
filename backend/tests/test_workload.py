"""Regression tests for database work on interactive paths."""
import asyncio
from contextlib import aclosing
from inspect import iscoroutinefunction

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.pool import QueuePool

from app.entrypoints.http.auth import login
from app.entrypoints.http.digital_human import _build_interview_history, _build_volcengine_system_role
from app.infra.database import Base
from app.models import InterviewSession, InterviewTurn
from app.services.interview.report_service import stream_interview_report
from app.services.interview.session_service import record_voice_interview_message


@pytest.fixture
def history():
    """Build a multi-turn interview in an isolated pool."""
    engine = create_engine("sqlite://", poolclass=QueuePool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(InterviewSession(id=1, user_id=1, resume_id=1, status="completed"))
        db.add_all(InterviewTurn(session_id=1, turn_index=i, question=f"q{i}", answer="答"*100)
                   for i in range(12))
        db.commit()
        db.expunge_all()
        yield db
    engine.dispose()


def test_login_runs_in_fastapi_worker():
    """Synchronous password verification must run on a worker."""
    assert not iscoroutinefunction(login)


def test_voice_write_loads_only_latest(history):
    """History size must not affect a single voice append."""
    history.query(InterviewSession).update({"status": "in_progress"})
    history.commit()
    loaded = []
    event.listen(history, "loaded_as_persistent", lambda _, row: loaded.append(type(row)))
    record_voice_interview_message(db=history, session_id=1, role="candidate", text="补充说明")
    assert loaded.count(InterviewTurn) == 1
    assert not history.in_transaction()


def test_reconnect_keeps_latest_complete_pair(history):
    """Older questions must never displace the last answer."""
    turns = history.query(InterviewTurn).order_by(InterviewTurn.turn_index).all()
    turns[-1].answer = "最新完整回答"
    role = _build_volcengine_system_role(target_title="开发", target_company="A", language="zh",
        difficulty="normal", jd_text="", interview_history=_build_interview_history(turns))
    assert "q11" in role and "最新完整回答" in role


def test_report_releases_connection_before_inference(history):
    """Stop immediately before the external call and inspect the pool."""
    async def inspect_request():
        """Simulate a consumer pausing on the model phase."""
        stream = stream_interview_report(db=history, user_id=1, session_id=1)
        async with aclosing(stream):
            async for phase in stream:
                if phase.phase == "request_llm":
                    return history.get_bind().pool.checkedout()
        raise AssertionError("missing model phase")

    assert asyncio.run(inspect_request()) == 0


def test_reconnect_reserves_space_for_transcript():
    """Long role details must leave room for the last answer and instructions."""
    role = _build_volcengine_system_role(
        target_title="T" * 180, target_company="C" * 180, language="en",
        difficulty="normal", jd_text="J" * 700, resume_text="R" * 700,
        interview_plan="P" * 600, interview_history="Q" * 890 + "LAST WORD",
    )
    assert len(role) <= 4000
    assert "LAST WORD" in role and role.endswith("avoid repeated questions.")

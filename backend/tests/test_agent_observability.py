"""Exercise the SSE service and usage ledger without real accounts or providers."""
import asyncio
import json
from unittest.mock import Mock, patch

import httpx
import pytest
from sqlalchemy import create_engine
from agents import RunConfig
from agents.tracing.spans import SpanImpl
from agents.tracing.traces import TraceImpl
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.agents.resume.harness import ResumeAgentHarness
from app.infra.database import Base
from app.models import Resume, User
from app.models.ai_usage import AIUsage
from app.runtime import resume_trace
from app.runtime.openai_agents_adapter import OpenAIAgentsStreamAdapter
from app.services.agent.resume_agent_run import ResumeAgentRunOrchestrator, ResumeAgentStreamInput
from app.services.agent.resume_agent_session_service import ResumeAgentSessionService, ResumeAgentSessionNotFound
from app.services.llm.usage import model_client, usage_scope
from app.state.store import AgentSessionStore

PRIVATE = "private-resume-header-token"


def test_non_eval_sdk_export_disabled():
    """A direct OpenAI provider must not export the native payload by default."""
    config = RunConfig(tracing_disabled=False, trace_include_sensitive_data=True)
    OpenAIAgentsStreamAdapter.apply_eval_trace_config(config)
    assert config.tracing_disabled and not config.trace_include_sensitive_data


def read_spans(capsys, session_id):
    """Separate opt-in SDK records from unrelated application output."""
    lines = [s for s in capsys.readouterr().err.splitlines() if s.startswith('{"object": "trace.span"')]
    assert PRIVATE not in "".join(lines) and session_id not in "".join(lines)
    return {s["span_data"]["name"]: s for s in map(json.loads, lines)}


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["completed", "failed", "cancelled", "disabled"])
async def test_stream_spans(tmp_path, monkeypatch, capsys, outcome):
    """Join HTTP attempts to durable usage and replay without logging untrusted text."""
    monkeypatch.setenv("RESUME_LOCAL_TRACE", "0" if outcome == "disabled" else "1")
    monkeypatch.setenv("AI_PRICING_JSON", json.dumps({
        "gateway/mock": {"version": PRIVATE, "input": 2, "output": 3},
    }))
    engine = create_engine(f"sqlite:///{tmp_path}/test.db")
    Base.metadata.create_all(engine)

    class SyntheticAgent:
        """Replace inference only, preserving storage, SSE and HTTP accounting."""

        async def optimize_stream(self, **kwargs):
            """Deliver a priced response before testing terminal conditions."""
            def respond(_):
                """Cancel while the transport is waiting, before receiving any usage."""
                if outcome == "cancelled":
                    raise asyncio.CancelledError()
                return httpx.Response(200, json={
                    "usage": {"prompt_tokens": 10, "completion_tokens": 2}, "text": PRIVATE,
                })

            transport = httpx.MockTransport(respond)
            async with model_client("gateway", "mock", transport=transport) as client:
                await client.post("https://fixture.invalid", content=PRIVATE)
            yield {"event_type": "tool_rejected", "tool_rejected": True,
                   "call_id": PRIVATE, "tool_id": PRIVATE, "result": {"message": PRIVATE}}
            if outcome == "failed":
                raise RuntimeError(PRIVATE)
            yield {"content": PRIVATE}

    with Session(engine) as db, usage_scope(engine, 1, "resume_agent"):
        db.add(User(id=1, email="synthetic@example.invalid", hashed_password=PRIVATE))
        db.add(Resume(id=1, title=PRIVATE, owner_id=1, content={"projects": []}))
        db.commit()
        service = ResumeAgentRunOrchestrator(db, agent_factory=SyntheticAgent)
        request = ResumeAgentStreamInput(PRIVATE, 1, 1, PRIVATE, PRIVATE)
        events = []
        try:
            async for event in service.stream_events(request):
                events.append(event)
        except asyncio.CancelledError:
            assert outcome == "cancelled"
        session_id = events[0]["session_id"]
        replay = service.replay_stream_events(session_id=session_id, user_id=1, after_sequence=0)
        assert bool(replay[-1].get("error")) == (outcome == "failed")
        assert bool(replay[-1].get("cancelled")) == (outcome == "cancelled")
        usage = db.query(AIUsage).one()
        assert usage.price_version == PRIVATE
        spans = read_spans(capsys, session_id)
        if outcome == "disabled":
            assert not spans
            return
        assert ("tool_rejected" in spans) == (outcome != "cancelled")
        assert "session.replay" in spans
        assert len({s["trace_id"] for s in spans.values()}) == 1
        root = spans["agent.run"]
        assert root["span_data"]["data"]["status"] == outcome
        model = spans["model.attempt"]
        assert model["parent_id"] == root["id"]
        data = model["span_data"]["data"]
        assert data["usage_request_id"] == usage.request_id
        if outcome == "cancelled":
            assert data["status"] == "cancelled" and usage.status == "failed"
            assert data["cost_usd"] is None and data["input_tokens"] is None
            return
        assert data["input_tokens"] == 10 and data["output_tokens"] == 2
        assert usage.estimated_cost_usd is not None and usage.id == data["usage_id"]
        assert float(data["cost_usd"]) == float(usage.estimated_cost_usd)


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["accept", "reject", "commit_failure"])
async def test_restore_decision(tmp_path, monkeypatch, capsys, decision):
    """Recover a persisted preview on a new worker and independently check the commit."""
    monkeypatch.setenv("RESUME_LOCAL_TRACE", "1")
    engine = create_engine(f"sqlite:///{tmp_path}/restore.db")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(User(id=1, email="test@example.invalid", hashed_password=PRIVATE))
        content = {"projects": [{"id": "p", "name": PRIVATE, "overview": "old"}]}
        db.add(Resume(id=1, title=PRIVATE, owner_id=1, content=content))
        db.commit()
        store = AgentSessionStore(db)
        ResumeAgentHarness(db).create_resume_session(
            session_id=PRIVATE, user_id=1, resume_id=1, user_message=PRIVATE, visible_modules=["projects"],
        )
        store.update_status(PRIVATE, "waiting_confirmation", current_step=PRIVATE)
        function = {
            "name": "update_overview",
            "arguments": {"section": "projects", "item_id": "p", "overview": PRIVATE},
        }
        call = {"id": PRIVATE, "type": "function", "function": function}
        store.append_event(
            session_id=PRIVATE, event_type="tool_call_previewed", source="resume_agent",
            payload={"call_id": PRIVATE, "tool_name": PRIVATE, "tool_call": call},
        )
        decisions = ResumeAgentSessionService(store)
        with pytest.raises(ResumeAgentSessionNotFound):
            await decisions.confirm_tool(session_id=PRIVATE, call_id=PRIVATE, confirmed=True, user_id=2)
        assert not read_spans(capsys, PRIVATE)
        with patch.object(store, "append_confirmation_event", side_effect=SQLAlchemyError(PRIVATE)):
            with pytest.raises(SQLAlchemyError):
                await decisions.confirm_tool(session_id=PRIVATE, call_id=PRIVATE, confirmed=True, user_id=1)
        failure = read_spans(capsys, PRIVATE)["session.decision"]
        assert failure["error"]["message"] == "database"
        assert failure["span_data"]["data"]["status"] == "failed"
        result = await decisions.confirm_tool(
            session_id=PRIVATE, call_id=PRIVATE, confirmed=decision != "reject", user_id=1, feedback=PRIVATE,
        )
        assert result.resumable
        original = read_spans(capsys, PRIVATE)["session.decision"]
        duplicate = await decisions.confirm_tool(session_id=PRIVATE, call_id=PRIVATE, confirmed=True, user_id=1)
        assert duplicate.duplicate
        repeated = read_spans(capsys, PRIVATE)["session.decision"]["span_data"]["data"]
        assert repeated["status"] == "duplicate" and "confirmed" not in repeated
        service = ResumeAgentRunOrchestrator(db, agent_factory=object)
        if decision == "commit_failure":
            monkeypatch.setattr(db, "commit", Mock(side_effect=SQLAlchemyError(PRIVATE)))
            with pytest.raises(SQLAlchemyError):
                service.resume_session(session_id=PRIVATE, user_id=1)
        else:
            assert service.resume_session(session_id=PRIVATE, user_id=1)["applied"] == (decision == "accept")
    with Session(engine) as reader:
        saved = reader.query(Resume).one()
        assert saved.content["projects"][0]["overview"] == (PRIVATE if decision == "accept" else "old")
    spans = read_spans(capsys, PRIVATE)
    assert len({s["trace_id"] for s in spans.values()}) == 1
    assert original["trace_id"] == spans["session.resume"]["trace_id"]
    assert original["span_data"]["data"]["confirmed"] == (decision != "reject")
    for key in ("session.resume", "session.commit"):
        expected = "failed" if decision == "commit_failure" else "completed"
        assert spans[key]["span_data"]["data"]["status"] == expected


@pytest.mark.parametrize("fault", [
    "trace.create_trace", "trace.start", "trace.finish", "root.create_span", "root.start",
    "child.create_span", "child.start", "child.export", "child.finish", "sink.write",
])
def test_trace_faults_leave_transactions_and_exceptions_intact(tmp_path, monkeypatch, capsys, fault):
    """Exercise both a durable commit and a business exception for each SDK failure."""
    monkeypatch.setenv("RESUME_LOCAL_TRACE", "1")
    engine = create_engine(f"sqlite:///{tmp_path}/fault.db")
    Base.metadata.create_all(engine)
    kind, method = fault.split(".")
    target = {"trace": TraceImpl, "root": SpanImpl, "child": SpanImpl, "sink": resume_trace.sys.stderr}[kind]
    if method.startswith("create_"):
        target = resume_trace._provider
    original = getattr(target, method)
    hits = []

    def inject(*args, **kwargs):
        """Select only the child when the root must start normally."""
        if kind == "child" and resume_trace._root.get() is None:
            return original(*args, **kwargs)
        hits.append(True)
        raise RuntimeError(PRIVATE)

    with Session(engine) as db, patch.object(target, method, inject):
        db.add(User(id=1, email="fault@example.invalid", hashed_password=PRIVATE))
        store = AgentSessionStore(db)
        store.create_session(session_id=PRIVATE, user_id=1, task_type="resume_optimization")
        service = ResumeAgentRunOrchestrator(db, agent_factory=object)
        with resume_trace.operation("agent.run", PRIVATE):
            service._commit_revision(store, PRIVATE, 2)
        assert resume_trace._root.get() is None
        failure = SQLAlchemyError(PRIVATE)
        with patch.object(db, "commit", side_effect=failure), pytest.raises(SQLAlchemyError) as caught:
            with resume_trace.operation("agent.run", PRIVATE):
                service._commit_revision(store, PRIVATE, 3)
        assert caught.value is failure
        assert resume_trace._root.get() is None
    assert len(hits) >= 2
    with Session(engine) as reader:
        saved = AgentSessionStore(reader).get_session(PRIVATE)
        assert saved and saved.metadata_json and saved.metadata_json["resume_revision"] == 2
    output = capsys.readouterr().err
    assert PRIVATE not in output
    if method in ("create_trace", "create_span", "start"):
        assert "trace.start_failed" in output

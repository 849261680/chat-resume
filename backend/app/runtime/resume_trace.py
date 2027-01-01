"""Opt-in local Agents SDK spans. Never bind the SDK's global scope or exporter."""
import asyncio
import json
import os
import sys
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from hashlib import sha256
from time import monotonic

from agents.tracing.provider import DefaultTraceProvider
from agents.tracing.span_data import CustomSpanData
from agents.tracing.spans import Span
from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError

from app.tools.resume.registry import RESUME_TOOL_REQUIRED_ARGS
from app.types.stream import ResumeStreamEvent, is_public_resume_tool_event

_provider = DefaultTraceProvider()
_root: ContextVar[Span[CustomSpanData] | None] = ContextVar("resume_root", default=None)


def digest(value: str) -> str:
    """Session IDs are random server UUIDs. Never expose raw SSE cursors."""
    return sha256(value.encode("utf-8", "replace")).hexdigest()[:32]


def finish(span: Span[CustomSpanData] | None, status: str, reason: str | None = None):
    """Bypass application log enrichment with client headers and session IDs."""
    if span is None:
        return
    with suppress(Exception):
        span.span_data.data["status"] = status
        if reason:
            span.set_error({"message": reason, "data": None})
        span.finish()
        if payload := span.export():
            sys.stderr.write(json.dumps(payload) + "\n")


def child(name: str) -> Span[CustomSpanData] | None:
    """Use an explicit parent even when SDK callbacks run in separate tasks."""
    parent = _root.get()
    if parent is None:
        return None
    span = _provider.create_span(CustomSpanData(name, {}), parent=parent)
    span.start()
    return span


@contextmanager
def operation(name: str, session_id: str | None = None):
    """Group authorized requests by session digest, with a separate root span per run."""
    trace = None
    token = None
    if session_id and os.getenv("RESUME_LOCAL_TRACE") == "1":
        trace = _provider.create_trace("resume", trace_id="trace_" + digest(session_id))
        trace.start()
        span = _provider.create_span(CustomSpanData(name, {}), parent=trace)
        span.start()
        token = _root.set(span)
    else:
        span = child(name)
    if span is None:
        yield {}
        return
    data = span.span_data.data
    start = monotonic()
    status, reason = "completed", None
    try:
        yield data
        if data.get("success") is False:
            status, reason = "failed", "tool"
    except (asyncio.CancelledError, GeneratorExit):
        status = "cancelled"
        raise
    except BaseException as exc:
        status = "failed"
        reason = "database" if isinstance(exc, SQLAlchemyError) else "execution"
        if isinstance(exc, HTTPException):
            reason = f"http_{exc.status_code}"
        raise
    finally:
        data["duration_ms"] = int((monotonic() - start) * 1000)
        finish(span, status, reason)
        if token is not None and trace is not None:
            _root.reset(token)
            trace.finish()


def tool_fields(tool: str | None, call: str | None) -> dict[str, str]:
    """Only server-declared tool names and opaque per-session call keys are safe."""
    root = _root.get()
    if root is None:
        return {}
    fields = {}
    if isinstance(tool, str) and tool in RESUME_TOOL_REQUIRED_ARGS:
        fields["tool"] = tool
    if isinstance(call, str):
        fields["call"] = digest(root.trace_id + call)
    return fields


def tool_event(event: ResumeStreamEvent):
    """Record only fixed lifecycle names and session-scoped call digests."""
    root = _root.get()
    if root is None or not is_public_resume_tool_event(dict(event)):
        return
    name = event["event_type"]
    span = child(name)
    if span is None:
        return
    span.span_data.data.update(tool_fields(event.get("tool_id"), event.get("call_id")))
    if name == "tool_call_failed":
        finish(span, "failed", "tool")
    else:
        finish(span, "observed")

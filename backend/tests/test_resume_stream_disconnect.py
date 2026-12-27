"""Exercise a connection drop while an approval is waiting."""
import asyncio
from collections.abc import AsyncIterator
from app.types.stream import ResumeStreamEvent
import pytest
from app.services.agent.approval_stream import ApprovalStream, stop_stream


@pytest.mark.asyncio
async def test_disconnect_keeps_waiting_run_but_owner_can_stop():
    """A refresh must not cancel the pending edit or grant another user control."""
    stopped = asyncio.Event()

    async def events() -> AsyncIterator[ResumeStreamEvent]:
        """Simulate two cards before either tool executes."""
        try:
            yield {"session_id": "batch"}
            yield {"tool_pending": True}
            await asyncio.Event().wait()
        finally:
            stopped.set()

    stream = ApprovalStream(7)
    output = stream.forward(events())
    await anext(output)
    await anext(output)
    await output.aclose()
    assert not stopped.is_set()
    assert not await stop_stream(8, "batch")
    assert await stop_stream(7, "batch")
    assert stopped.is_set()
    assert not await stop_stream(7, "batch")


@pytest.mark.asyncio
async def test_disconnect_during_generation_cancels_model():
    """Only runs already waiting on a confirmation may outlive a tab."""
    stopped = asyncio.Event()

    async def events() -> AsyncIterator[ResumeStreamEvent]:
        """Simulate a model still generating its first response."""
        try:
            yield {"session_id": "running"}
            await asyncio.Event().wait()
        finally:
            stopped.set()

    output = ApprovalStream(7).forward(events())
    await anext(output)
    await output.aclose()
    await asyncio.wait_for(stopped.wait(), timeout=1)

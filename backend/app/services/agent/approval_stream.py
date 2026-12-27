"""Allow a waiting approval to survive an SSE disconnect on its worker."""
import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import suppress

from app.types.stream import ResumeStreamEvent

_runs: dict[tuple[int, str], asyncio.Task[None]] = {}


async def stop_stream(user_id: int, session_id: str) -> bool:
    """Only an explicit stop by the owner cancels a detached approval."""
    task = _runs.get((user_id, session_id))
    if not task:
        return False
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
    return True


class ApprovalStream:
    """Separate the model task from the browser connection during human review."""

    def __init__(self, user_id: int):
        """Keep an event queue only while the original tab is attached."""
        self.user_id = user_id
        self.attached = True
        self.waiting = False
        self.queue: asyncio.Queue[ResumeStreamEvent | None] = asyncio.Queue(maxsize=64)

    async def forward(self, events: AsyncIterator[ResumeStreamEvent]) -> AsyncGenerator[ResumeStreamEvent, None]:
        """Cancel normal generations on disconnect, bound detached approvals to ten minutes."""
        task = asyncio.create_task(self._produce(events))
        try:
            while (event := await self.queue.get()) is not None:
                yield event
            if not task.cancelled():
                await task
        finally:
            self.attached = False
            # Release a blocked writer if the client left with a full buffer.
            while not self.queue.empty():
                self.queue.get_nowait()
            if self.waiting and not task.done():
                timer = asyncio.get_running_loop().call_later(600, task.cancel)
                task.add_done_callback(lambda _: timer.cancel())
            elif not task.done():
                task.cancel()

    async def _produce(self, events: AsyncIterator[ResumeStreamEvent]) -> None:
        """After disconnect the existing durable event log feeds the restored tab."""
        task = asyncio.current_task()
        assert task is not None
        key = None
        try:
            async for event in events:
                if event.get("session_id"):
                    key = (self.user_id, event["session_id"])
                    _runs[key] = task
                self.waiting = bool(event.get("tool_pending"))
                if self.attached:
                    await self.queue.put(event)
        finally:
            if key:
                _runs.pop(key, None)
            if self.attached:
                await self.queue.put(None)

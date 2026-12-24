"""验证应用启动与关闭时的会话清理任务。"""

import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from app.main import SessionLocal, app, settings


class AppLifespanTests(IsolatedAsyncioTestCase):
    """覆盖应用生命周期内后台任务的管理。"""

    async def test_sweeper_starts_and_stops_with_app(self):
        """启动时清理一次，关闭时等待定时任务退出。"""
        started = asyncio.Event()
        tasks = []

        async def run_sweeper(timeout: int):
            """记录实际运行的任务，等待应用取消它。"""
            tasks.append(asyncio.current_task())
            started.set()
            await asyncio.Event().wait()

        with patch("app.runtime.session_sweeper.sweep_timed_out_sessions") as sweep, patch(
            "app.main._sweeper_loop", run_sweeper
        ):
            sweep.return_value = 0
            async with app.router.lifespan_context(app):
                await asyncio.wait_for(started.wait(), timeout=2)
                sweep.assert_awaited_once_with(
                    SessionLocal, settings.AGENT_SESSION_CONFIRMATION_TIMEOUT_SECONDS
                )
                self.assertEqual(len(tasks), 1)
            self.assertTrue(tasks[0].cancelled())

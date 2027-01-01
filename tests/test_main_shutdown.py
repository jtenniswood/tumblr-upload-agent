import signal
import unittest
from unittest.mock import AsyncMock, Mock, patch

from app.main import main


class MainShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def test_repeated_shutdown_signals_run_one_stop(self):
        handlers = {}
        system = Mock(stop=AsyncMock())

        async def start():
            handlers[signal.SIGTERM](signal.SIGTERM, None)
            handlers[signal.SIGTERM](signal.SIGTERM, None)
            return True

        system.start = AsyncMock(side_effect=start)
        with (
            patch("app.main.TumblrUploadSystem", return_value=system),
            patch("app.main.signal.signal", side_effect=lambda sig, handler: handlers.update({sig: handler})),
        ):
            self.assertEqual(await main(), 0)
        system.stop.assert_awaited_once()

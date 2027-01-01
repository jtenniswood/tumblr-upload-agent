import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.agents.rate_limiter import RateLimitingAgent
from app.models.config import RateLimitConfig


class RateLimiterTests(unittest.IsolatedAsyncioTestCase):
    async def test_daily_upload_cap_unblocks_at_midnight(self):
        limiter = RateLimitingAgent(config=RateLimitConfig(
            upload_delay=0, max_uploads_per_hour=10, max_uploads_per_day=1, burst_limit=5,
        ))
        now = datetime(2027, 1, 1, 23, 59, 57)
        elapsed = 100.0

        async def advance(seconds):
            nonlocal now, elapsed
            now += timedelta(seconds=seconds)
            elapsed += seconds

        with (
            patch("app.agents.rate_limiter.datetime") as calendar,
            patch("app.agents.rate_limiter.time", SimpleNamespace(monotonic=lambda: elapsed)),
            patch("app.agents.rate_limiter.asyncio.sleep", new=AsyncMock(side_effect=advance)) as sleep,
        ):
            calendar.now.side_effect = lambda: now
            await limiter.record_upload()
            self.assertFalse(await limiter.should_allow_upload())
            self.assertEqual(await limiter.wait_for_next_slot(), 3)
            sleep.assert_awaited_once_with(3)
            self.assertTrue(limiter.get_rate_limit_status()["can_upload_now"])
            self.assertEqual(limiter.daily_uploads, 0)
            self.assertEqual(limiter.hourly_uploads, 0)
            await limiter.record_upload()
            self.assertEqual(limiter.daily_uploads, 1)

    async def test_hourly_window_and_rolling_burst_keep_status_in_sync(self):
        limiter = RateLimitingAgent(config=RateLimitConfig(
            upload_delay=0, max_uploads_per_hour=1, max_uploads_per_day=10, burst_limit=1,
        ))
        with (
            patch("app.agents.rate_limiter.datetime") as calendar,
            patch("app.agents.rate_limiter.time") as clock,
        ):
            calendar.now.return_value = datetime(2027, 1, 1, 12, 59, 58)
            clock.monotonic.return_value = 100
            await limiter.record_upload()
            calendar.now.return_value += timedelta(seconds=2)
            clock.monotonic.return_value = 102

            self.assertEqual(await limiter.get_estimated_wait_time(), 58)
            self.assertEqual(limiter.get_rate_limit_status()["hourly_uploads"], 0)
            self.assertEqual(limiter.get_rate_limit_status()["daily_uploads"], 1)
            clock.monotonic.return_value = 160

            self.assertTrue(await limiter.should_allow_upload())
            self.assertEqual(limiter.get_rate_limit_status()["uploads_in_burst_window"], 0)

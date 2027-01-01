import asyncio
import time
from collections import deque
from datetime import date, datetime, timedelta
from typing import Optional

from pydantic import Field

from app.agents.base import BaseAgent
from app.models.config import RateLimitConfig


class RateLimitingAgent(BaseAgent):
    """Manage upload spacing, burst limits, and calendar limits."""

    agent_type: str = "rate_limiter"
    config: RateLimitConfig
    last_upload_time: Optional[float] = None
    upload_times: deque[float] = Field(default_factory=deque)
    daily_uploads: int = 0
    hourly_uploads: int = 0
    last_reset_date: date = Field(default_factory=date.today)
    current_hour: int = Field(default_factory=lambda: datetime.now().hour)

    async def _start_work(self):
        self.logger.info("rate_limiter_started",
                         upload_delay=self.config.upload_delay,
                         max_per_hour=self.config.max_uploads_per_hour,
                         max_per_day=self.config.max_uploads_per_day,
                         burst_limit=self.config.burst_limit)

    async def _stop_work(self):
        self.logger.info("rate_limiter_stopped")

    def _refresh_windows(self, now: datetime, elapsed: float) -> None:
        day_changed = now.date() != self.last_reset_date
        if day_changed:
            self.daily_uploads = 0
            self.last_reset_date = now.date()
        if day_changed or now.hour != self.current_hour:
            self.hourly_uploads = 0
            self.current_hour = now.hour
        while self.upload_times and elapsed - self.upload_times[0] >= 60:
            self.upload_times.popleft()

    def _spacing_remaining(self, elapsed: float) -> float:
        if self.last_upload_time is None:
            return 0
        return max(0, self.config.upload_delay - (elapsed - self.last_upload_time))

    def _calculate_wait_time(self) -> float:
        now = datetime.now()
        elapsed = time.monotonic()
        self._refresh_windows(now, elapsed)
        wait = self._spacing_remaining(elapsed)

        if len(self.upload_times) >= self.config.burst_limit:
            # This also handles a burst limit lowered while uploads are still in the window.
            first_allowed = self.upload_times[-self.config.burst_limit]
            wait = max(wait, 60 - (elapsed - first_allowed))
        if self.hourly_uploads >= self.config.max_uploads_per_hour:
            next_hour = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
            wait = max(wait, (next_hour - now).total_seconds())
        if self.daily_uploads >= self.config.max_uploads_per_day:
            next_day = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
            wait = max(wait, (next_day - now).total_seconds())
        return wait

    async def should_allow_upload(self) -> bool:
        return self._calculate_wait_time() == 0

    async def record_upload(self):
        elapsed = time.monotonic()
        self._refresh_windows(datetime.now(), elapsed)
        self.last_upload_time = elapsed
        self.upload_times.append(elapsed)
        self.hourly_uploads += 1
        self.daily_uploads += 1
        self.logger.info("upload_recorded",
                         hourly_uploads=self.hourly_uploads,
                         daily_uploads=self.daily_uploads,
                         uploads_in_burst_window=len(self.upload_times))

    async def wait_for_next_slot(self) -> float:
        """Wait until all limits allow another upload."""
        wait = self._calculate_wait_time()
        if wait == 0:
            return 0

        started = time.monotonic()
        while wait > 0:
            self.logger.info("waiting_for_rate_limit", wait_time=wait)
            await asyncio.sleep(wait)
            wait = self._calculate_wait_time()
        return time.monotonic() - started

    def get_rate_limit_status(self) -> dict:
        elapsed = time.monotonic()
        self._refresh_windows(datetime.now(), elapsed)
        hourly_remaining = max(0, self.config.max_uploads_per_hour - self.hourly_uploads)
        daily_remaining = max(0, self.config.max_uploads_per_day - self.daily_uploads)
        burst_remaining = max(0, self.config.burst_limit - len(self.upload_times))
        delay_remaining = self._spacing_remaining(elapsed)
        return {
            "hourly_uploads": self.hourly_uploads,
            "hourly_limit": self.config.max_uploads_per_hour,
            "hourly_remaining": hourly_remaining,
            "daily_uploads": self.daily_uploads,
            "daily_limit": self.config.max_uploads_per_day,
            "daily_remaining": daily_remaining,
            "delay_remaining": delay_remaining,
            "burst_remaining": burst_remaining,
            "uploads_in_burst_window": len(self.upload_times),
            "can_upload_now": (
                delay_remaining == 0
                and burst_remaining > 0
                and hourly_remaining > 0
                and daily_remaining > 0
            ),
        }

    async def reset_counters(self):
        self.hourly_uploads = 0
        self.daily_uploads = 0
        self.upload_times.clear()
        self.last_upload_time = None
        self.logger.info("rate_limit_counters_reset")

    async def get_estimated_wait_time(self) -> float:
        return self._calculate_wait_time()

"""
Async-aware rate limiter with jitter, daily counter, and exponential back-off.

Two separate instances are used at runtime:
  • Google Maps scraping  – default 60 s ± 10 % jitter
  • Website enrichment    – default  3 s ± 10 % jitter
"""

from __future__ import annotations

import asyncio
import random
import time
import threading
from datetime import date
from typing import Optional

from core.storage import Storage


class RateLimiter:
    """
    Thread-safe *and* async-safe rate limiter.

    • ``wait()``        – blocking (for threads / enrichment)
    • ``async_wait()``  – non-blocking (for Playwright coroutines)
    """

    def __init__(
        self,
        name: str,
        interval: float,
        storage: Storage,
        daily_budget: Optional[int] = None,
        max_retries: int = 3,
        backoff_base: float = 120.0,
        jitter: float = 0.10,
    ):
        self.name = name
        self.interval = interval
        self.storage = storage
        self.daily_budget = daily_budget
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.jitter = jitter

        self._lock = threading.Lock()
        self._async_lock = asyncio.Lock()
        self._last_request: float = 0.0
        self._daily_count: int = 0
        self._daily_date: date = date.today()

        self._restore_daily_count()

    # ------------------------------------------------------------------
    # Interval with jitter
    # ------------------------------------------------------------------

    def _jittered_interval(self) -> float:
        lo = self.interval * (1 - self.jitter)
        hi = self.interval * (1 + self.jitter)
        return random.uniform(lo, hi)

    # ------------------------------------------------------------------
    # Sync wait (used by enrichment in threads)
    # ------------------------------------------------------------------

    def wait(self) -> None:
        with self._lock:
            self._maybe_reset_daily()
            now = time.monotonic()
            elapsed = now - self._last_request
            needed = self._jittered_interval()
            if elapsed < needed:
                sleep_for = needed - elapsed
                self._lock.release()
                try:
                    time.sleep(sleep_for)
                finally:
                    self._lock.acquire()
            self._last_request = time.monotonic()

    # ------------------------------------------------------------------
    # Async wait (used by Playwright discovery coroutines)
    # ------------------------------------------------------------------

    async def async_wait(self) -> None:
        async with self._async_lock:
            self._maybe_reset_daily()
            now = time.monotonic()
            elapsed = now - self._last_request
            needed = self._jittered_interval()
            if elapsed < needed:
                await asyncio.sleep(needed - elapsed)
            self._last_request = time.monotonic()

    # ------------------------------------------------------------------
    # Request logging
    # ------------------------------------------------------------------

    def record_request(
        self,
        request_type: str,
        endpoint: str,
        status_code: int = 200,
    ) -> None:
        with self._lock:
            self._maybe_reset_daily()
            self._daily_count += 1
        self.storage.log_request(request_type, endpoint, status_code)

    # ------------------------------------------------------------------
    # Back-off
    # ------------------------------------------------------------------

    def backoff_delay(self, attempt: int) -> float:
        """Exponential backoff: base × 2^attempt, capped at 30 min."""
        delay = self.backoff_base * (2 ** attempt)
        return min(delay, 1800)

    # ------------------------------------------------------------------
    # Daily budget helpers
    # ------------------------------------------------------------------

    @property
    def daily_count(self) -> int:
        with self._lock:
            self._maybe_reset_daily()
            return self._daily_count

    @property
    def budget_remaining(self) -> Optional[int]:
        if self.daily_budget is None:
            return None
        return max(0, self.daily_budget - self.daily_count)

    @property
    def budget_exhausted(self) -> bool:
        if self.daily_budget is None:
            return False
        return self.daily_count >= self.daily_budget

    def set_interval(self, seconds: float) -> None:
        with self._lock:
            self.interval = max(1.0, seconds)

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _maybe_reset_daily(self) -> None:
        today = date.today()
        if today != self._daily_date:
            self._daily_count = 0
            self._daily_date = today

    def _restore_daily_count(self) -> None:
        today_str = date.today().isoformat()
        count = self.storage.count_requests_since(today_str, self.name)
        with self._lock:
            self._daily_count = count
            self._daily_date = date.today()

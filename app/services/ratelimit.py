"""A sliding-window rate limiter held in memory.
In order to adhere to LLM quota
"""
#dependencies

import time
from collections import deque
import asyncio
import heapq
import itertools
import time
from collections import deque


class SlidingWindowLimiter:
    def __init__(self, limit: int, window_seconds: float) -> None:
        self.limit = limit
        self.window = window_seconds
        self._hits: deque[float] = deque()

    def check(self) -> float | None:
        """Count this request if there's room and return None. If the limit
        has been reached, return the seconds until a slot frees up."""
        now = time.monotonic()
        while self._hits and now - self._hits[0] >= self.window:
            self._hits.popleft()
        if len(self._hits) >= self.limit:
            return self.window - (now - self._hits[0])
        self._hits.append(now)
        return None



# One limiter for single-lead intake, shared by POST /api/ingest and the web
# form: both spend the same LLM quota.
ingest_limiter = SlidingWindowLimiter(limit=10, window_seconds=60)



class PriorityRateGate:
    """At most `limit` call starts per rolling window, shared by every caller.

    Callers wait for a slot instead of being refused. A caller with a person
    waiting on the response is always served before background work (CSV
    rows); within each kind, first come, first served. In-memory, so it is
    valid because the app runs as one process.
    """

    def __init__(self, limit: int, window_seconds: float):
        self.limit = limit
        self.window = window_seconds
        self._starts: deque[float] = deque()
        self._queue: list[tuple[int, int]] = []  # (0 interactive | 1 background, arrival order)
        self._arrivals = itertools.count()

    async def wait(self, *, background: bool = False) -> float:
        """Wait for a slot; returns the seconds spent waiting."""
        ticket = (1 if background else 0, next(self._arrivals))
        heapq.heappush(self._queue, ticket)
        queued_at = time.monotonic()
        try:
            while True:
                now = time.monotonic()
                while self._starts and now - self._starts[0] >= self.window:
                    self._starts.popleft()
                if self._queue[0] == ticket and len(self._starts) < self.limit:
                    heapq.heappop(self._queue)
                    self._starts.append(now)
                    return now - queued_at
                await asyncio.sleep(0.2)
        except asyncio.CancelledError:
            # A cancelled caller (shutdown, closed request) must not block the queue.
            self._queue.remove(ticket)
            heapq.heapify(self._queue)
            raise


# Gemini 3.5 Flash-Lite free tier: 15 requests a minute. Every call goes
# through this, from the API, the form and CSV rows alike.
gemini_gate = PriorityRateGate(limit=15, window_seconds=60)
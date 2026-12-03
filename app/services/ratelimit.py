"""A sliding-window rate limiter held in memory.
In order to adhere to LLM quota
"""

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
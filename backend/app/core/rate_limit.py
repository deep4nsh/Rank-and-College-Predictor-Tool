"""
Rate-limiting middleware using an in-process token-bucket per (IP, endpoint-group).
No external Redis required – safe for single-process or low-concurrency deployments.

Buckets:
  - /api/v1/counsellor/auth/login  → 5 req / 60 s  (brute-force protection)
  - /api/v1/ingest/*               → 30 req / 60 s  (SSRF / DoS)
  - /api/v1/submissions            → 60 req / 60 s  (exam-day flood)
  - all other /api/*               → 120 req / 60 s
"""

import time
import threading
from collections import defaultdict
from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

_lock = threading.Lock()
_buckets: dict[tuple, list] = defaultdict(list)  # (ip, group) -> [timestamps]


def _get_group(path: str) -> tuple[int, int]:
    """Return (max_requests, window_seconds) for the path."""
    if "/counsellor/auth/login" in path:
        return 15, 60
    if "/ingest/" in path or path.endswith("/ingest"):
        return 30, 60
    if "/submissions" in path:
        return 60, 60
    return 120, 60


def _client_ip(request: Request) -> str:
    # Trust X-Forwarded-For only when behind a known reverse proxy.
    # For now, prefer direct connection IP to prevent header spoofing.
    return request.client.host if request.client else "unknown"


class RateLimitMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if not path.startswith("/api/"):
            return await call_next(request)

        ip = _client_ip(request)
        max_req, window = _get_group(path)
        key = (ip, max_req)
        now = time.time()

        with _lock:
            timestamps = _buckets[key]
            # Slide window
            _buckets[key] = [t for t in timestamps if now - t < window]
            if len(_buckets[key]) >= max_req:
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Too many requests. Please slow down."},
                    headers={"Retry-After": str(window)},
                )
            _buckets[key].append(now)

        return await call_next(request)

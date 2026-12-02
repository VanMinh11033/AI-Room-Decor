import time
from collections import defaultdict, deque
from threading import Lock
from typing import Callable

from fastapi import HTTPException, Request, status

from app.core.config import settings


class SlidingWindowRateLimiter:
    """
    Thread-safe in-memory Sliding Window Rate Limiter.

    NOTE ON MULTI-WORKER DEPLOYMENTS:
    This rate limiter maintains state in-memory per worker process.
    On single-worker/single-container hosting (such as Render Free tier),
    this provides effective defense against spam, DoS, and quota depletion.
    For multi-worker or multi-node production clusters, a distributed Redis
    store is recommended to share request counts across worker processes.
    """

    def __init__(self, max_requests: int, window_seconds: int, scope: str = "default") -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.scope = scope
        self._history: dict[str, deque[float]] = defaultdict(deque)
        self._lock = Lock()

    def _resolve_client_key(self, request: Request) -> str:
        # Check if user is authenticated in request.state
        user = getattr(request.state, "user", None)
        if user and getattr(user, "id", None):
            return f"{self.scope}:user:{user.id}"

        # Otherwise resolve IP
        forwarded_for = request.headers.get("x-forwarded-for")
        if forwarded_for:
            client_ip = forwarded_for.split(",")[0].strip()
        elif request.client and request.client.host:
            client_ip = request.client.host
        else:
            client_ip = "127.0.0.1"
        return f"{self.scope}:ip:{client_ip}"

    def check(self, key: str, now: float | None = None, max_override: int | None = None) -> tuple[bool, int]:
        now = now or time.time()
        window_start = now - self.window_seconds
        allowed_max = max_override or self.max_requests

        with self._lock:
            timestamps = self._history[key]
            # Prune timestamps outside current sliding window
            while timestamps and timestamps[0] < window_start:
                timestamps.popleft()

            if len(timestamps) >= allowed_max:
                # Calculate retry_after seconds based on oldest timestamp in window
                oldest = timestamps[0]
                retry_after = max(1, int(oldest + self.window_seconds - now))
                return False, retry_after

            timestamps.append(now)
            return True, 0

    def reset(self) -> None:
        with self._lock:
            self._history.clear()

    def __call__(self, request: Request) -> None:
        # Skip rate limiting during automated test suite unless explicitly enabled
        if settings.is_testing and not getattr(request.state, "force_rate_limit", False):
            return

        if not settings.rate_limit_enabled:
            return

        # Resolve user or client IP
        user = getattr(request.state, "user", None)
        user_id = getattr(user, "id", None) if user else None
        if not user_id:
            auth = request.headers.get("authorization")
            if auth and auth.lower().startswith("bearer "):
                token = auth[7:].strip()
                try:
                    from app.core.security import decode_token
                    sub = decode_token(token, "access")
                    if sub and str(sub).isdigit():
                        user_id = int(sub)
                except Exception:
                    pass

        is_demo = False
        if (
            self.scope == "design_generation"
            and user_id
            and bool(getattr(settings, "enable_graduation_demo", False))
        ):
            db_gen = None
            db = None
            try:
                from app.core.database import SessionLocal, get_db
                from app.services.ai_quota_service import AIQuotaService

                req_app = getattr(request, "app", None)
                override = req_app.dependency_overrides.get(get_db) if req_app else None
                if override is not None:
                    db_gen = override()
                    db = next(db_gen)
                else:
                    db = SessionLocal()
                is_demo = AIQuotaService(db).is_graduation_demo_user(user_id)
            except Exception:
                is_demo = False
            finally:
                if db_gen is not None:
                    try:
                        db_gen.close()
                    except Exception:
                        pass
                elif db is not None:
                    try:
                        db.close()
                    except Exception:
                        pass

        if user_id:
            key = f"{self.scope}:user:{user_id}"
        else:
            forwarded_for = request.headers.get("x-forwarded-for")
            if forwarded_for:
                client_ip = forwarded_for.split(",")[0].strip()
            elif request.client and request.client.host:
                client_ip = request.client.host
            else:
                client_ip = "127.0.0.1"
            key = f"{self.scope}:ip:{client_ip}"

        dev_override = self.max_requests * 10 if settings.app_env.lower() == "development" else None
        effective_max = max(getattr(settings, "graduation_demo_burst_limit", 15), dev_override or 0) if is_demo else dev_override

        allowed, retry_after = self.check(key, max_override=effective_max)
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Quá nhiều yêu cầu ({self.scope}). Vui lòng thử lại sau {retry_after} giây.",
                headers={"Retry-After": str(retry_after)},
            )


# Standard rate limiters for sensitive endpoints
auth_rate_limiter = SlidingWindowRateLimiter(max_requests=10, window_seconds=60, scope="auth")
room_upload_rate_limiter = SlidingWindowRateLimiter(max_requests=10, window_seconds=300, scope="room_upload")
room_analyze_rate_limiter = SlidingWindowRateLimiter(max_requests=5, window_seconds=300, scope="room_analyze")
design_generation_rate_limiter = SlidingWindowRateLimiter(max_requests=3, window_seconds=300, scope="design_generation")

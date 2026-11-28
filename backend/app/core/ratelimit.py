"""Rate limiting shared by all workers (Redis), failing open to memory.

* Storage: Redis at REDIS_URL, so every Gunicorn worker and instance shares
  one counter. If Redis is unreachable, limits fall back to per-process
  memory until it comes back (``in_memory_fallback_enabled``), and storage
  errors never fail a request (``swallow_errors``).
* Key: the signed-in user's id, otherwise the client IP. The IP comes from
  ``request.client``, which ProxyHeadersMiddleware sets from
  X-Forwarded-For only when the connection comes from TRUSTED_PROXY_IPS,
  so clients can't pick their own IP by sending the header.
* Defaults: DEFAULT_LIMIT on every endpoint (applied by the middleware),
  tighter per-endpoint limits via ``@limiter.limit``. Counters are per
  endpoint, not per URL, so /issues/save/1 and /issues/save/2 share one.
"""

import logging

import jwt
from fastapi import Request
from slowapi import Limiter

from app.core.config import get_settings

logger = logging.getLogger(__name__)

settings = get_settings()

DEFAULT_LIMIT = "60/minute"


def _storage_uri() -> str:
    url = settings.REDIS_URL
    if url.startswith(("redis://", "rediss://", "redis+unix://")):
        return url
    if url.startswith("unix://"):
        # The `limits` library names the socket scheme redis+unix://.
        return "redis+" + url
    logger.warning("Rate limiting uses per-process memory (REDIS_URL is not a redis:// URL)")
    return "memory://"


def rate_limit_key(request: Request) -> str:
    """User id from a valid bearer token, else the (proxy-resolved) client IP."""
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        try:
            claims = jwt.decode(
                auth_header[7:], settings.SECRET_KEY, algorithms=[settings.ALGORITHM]
            )
            if claims.get("sub"):
                return f"user:{claims['sub']}"
        except jwt.PyJWTError:
            pass
    return f"ip:{request.client.host if request.client else 'unknown'}"


limiter = Limiter(
    key_func=rate_limit_key,
    default_limits=[DEFAULT_LIMIT],
    storage_uri=_storage_uri(),
    storage_options={"socket_connect_timeout": 0.5, "socket_timeout": 0.5},  # type: ignore[dict-item]
    in_memory_fallback_enabled=True,
    swallow_errors=True,
    key_prefix=f"{settings.REDIS_PREFIX}rl",
    key_style="endpoint",
    headers_enabled=False,
)


async def enforce_default_limit(request: Request) -> None:
    """App-wide dependency applying DEFAULT_LIMIT to endpoints without their own.

    slowapi's middleware finds endpoints by scanning ``app.routes``, which
    misses routes inside FastAPI's included routers, so defaults were never
    applied. A dependency runs after routing and knows the endpoint.
    """
    handler = request.scope.get("endpoint")
    if handler is None or getattr(request.state, "_rate_limiting_complete", False):
        return
    name = f"{handler.__module__}.{handler.__name__}"
    if name in limiter._route_limits or name in limiter._exempt_routes:
        return  # decorated endpoints are checked by their decorator
    limiter._check_request_limit(request, handler, True)

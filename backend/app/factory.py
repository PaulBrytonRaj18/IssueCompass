"""Application factory.

``create_app()`` builds a configured FastAPI app with no side effects at
import time (no DNS lookups, no connections). Startup work happens in the
lifespan, so tests and tools can import the modules freely.

Middleware order (outermost first):
  ProxyHeaders     -> resolve the real client IP from trusted proxies only
  RequestContext   -> request id, access log, metrics
  SecurityHeaders  -> response hardening headers
  CORS, GZip
Rate limits: per-endpoint decorators plus an app-wide dependency for the
default limit (app.core.ratelimit), stored in Redis.
"""

import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import sentry_sdk
from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from pythonjsonlogger import json as jsonlogger
from slowapi.errors import RateLimitExceeded
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.core.config import Settings, get_settings
from app.core.middleware import RequestContextMiddleware, SecurityHeadersMiddleware
from app.core.ratelimit import enforce_default_limit, limiter
from app.routes import auth, github, issues, system

logger = logging.getLogger("issuecompass")

API_PREFIX = "/api/v1"


class JsonLogFormatter(jsonlogger.JsonFormatter):
    def add_fields(self, log_data, record, message_dict):
        super().add_fields(log_data, record, message_dict)
        log_data["timestamp"] = datetime.now(timezone.utc).isoformat()
        log_data["level"] = record.levelname
        if not log_data.get("name"):
            log_data["name"] = record.name


def configure_logging() -> None:
    root = logging.getLogger()
    if any(isinstance(h.formatter, JsonLogFormatter) for h in root.handlers):
        return
    handler = logging.StreamHandler()
    handler.setFormatter(JsonLogFormatter("%(timestamp)s %(level)s %(name)s %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)


def _allowed_origins(settings: Settings) -> list[str]:
    raw = ",".join(
        filter(None, [settings.ALLOWED_ORIGINS, settings.ALLOW_ORIGINS, settings.FRONTEND_URL])
    )
    return list(dict.fromkeys(o.strip() for o in raw.split(",") if o.strip()))


def _trusted_proxies(settings: Settings) -> list[str] | str:
    value = settings.TRUSTED_PROXY_IPS.strip()
    if value == "*":
        return "*"
    return [p.strip() for p in value.split(",") if p.strip()]


@asynccontextmanager
async def lifespan(app: FastAPI):
    from app.core import database
    from app.core.cache import close_redis, init_redis
    from app.core.queue import close_queue
    from app.services import ai_service, github_service

    settings: Settings = app.state.settings
    logger.info("IssueCompass API starting up (db pool: %s)", database._pool_label)
    database.log_dns_diagnostics()

    if app.state.config_errors:
        for err in app.state.config_errors:
            logger.error("CONFIG: %s", err)
        if not settings.DEBUG:
            logger.error("CONFIG: %d fatal issue(s) — shutting down", len(app.state.config_errors))
            raise SystemExit(1)

    try:
        await init_redis()
    except Exception as exc:
        logger.warning("Redis: init failed — %s", exc)

    logger.info("IssueCompass API ready")
    yield

    logger.info("IssueCompass API shutting down")
    for closer in (
        database.close_db,
        ai_service.close_client,
        github_service.close_client,
        close_queue,
    ):
        try:
            await closer()
        except Exception as exc:
            logger.warning("Shutdown: %s failed: %s", getattr(closer, "__name__", closer), exc)
    await close_redis()


async def rate_limit_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    """429 with a correct Retry-After (seconds until the window resets)."""
    retry_after = 60
    try:
        limit_item, args = request.state.view_rate_limit
        reset_at, _remaining = request.app.state.limiter.limiter.get_window_stats(limit_item, *args)
        retry_after = max(1, int(reset_at - time.time()) + 1)
    except Exception:
        pass
    return JSONResponse(
        {"detail": "Rate limit exceeded. Try again later."},
        status_code=429,
        headers={"Retry-After": str(retry_after)},
    )


async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    request_id = getattr(request.state, "request_id", None)
    logger.exception(
        "[%s] Unhandled %s on %s %s",
        request_id,
        type(exc).__name__,
        request.method,
        request.url.path,
    )
    return JSONResponse(
        {"detail": "Internal server error", "error_id": request_id}, status_code=500
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging()

    if settings.SENTRY_DSN:
        sentry_sdk.init(
            dsn=settings.SENTRY_DSN,
            environment="development" if settings.DEBUG else "production",
            traces_sample_rate=0.1,
            profiles_sample_rate=0.1,
        )

    app = FastAPI(
        title="IssueCompass API",
        description="Match open-source contributors to issues they can actually solve.",
        version=settings.APP_VERSION,
        lifespan=lifespan,
        # Rate limits for endpoints without their own @limiter.limit.
        dependencies=[Depends(enforce_default_limit)],
    )
    app.state.settings = settings
    app.state.config_errors = settings.check_errors()
    app.state.limiter = limiter

    app.add_exception_handler(RateLimitExceeded, rate_limit_handler)  # type: ignore[arg-type]
    app.add_exception_handler(Exception, unhandled_exception_handler)

    # add_middleware wraps outward: the last added runs first.
    app.add_middleware(GZipMiddleware, minimum_size=1000)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_allowed_origins(settings),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID", "X-Metrics-Key"],
    )
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=_trusted_proxies(settings))

    app.include_router(system.router)
    app.include_router(auth.router, prefix=API_PREFIX)
    app.include_router(github.router, prefix=API_PREFIX)
    app.include_router(issues.router, prefix=API_PREFIX)
    return app

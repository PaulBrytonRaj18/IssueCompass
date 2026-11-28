"""Service endpoints: root, health checks and metrics."""

import hmac

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy import text

from app.core.cache import cache_ping, cache_stats
from app.core.config import get_settings
from app.core.database import AsyncSessionLocal, get_pool_status
from app.core.middleware import metrics as request_metrics
from app.core.ratelimit import limiter

router = APIRouter()


async def _database_ok() -> bool:
    try:
        async with AsyncSessionLocal() as session:
            await session.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


async def _redis_ok() -> bool:
    try:
        return bool(await cache_ping())
    except Exception:
        return False


@router.get("/", include_in_schema=False)
@limiter.exempt
async def root():
    settings = get_settings()
    return {
        "name": "IssueCompass API",
        "version": settings.APP_VERSION,
        "status": "running",
        "docs": "/docs",
    }


@router.head("/", include_in_schema=False)
@router.head("/health", include_in_schema=False)
@router.head("/health/live", include_in_schema=False)
@limiter.exempt
async def head_ok():
    return Response(status_code=200)


@router.get("/health/live")
@limiter.exempt
async def live():
    """Liveness: the process is up and serving. Never touches dependencies,
    so a database outage doesn't make the platform restart healthy instances."""
    return {"status": "ok"}


@router.get("/health/ready")
@limiter.exempt
async def ready():
    """Readiness: 200 only when the database answers (Redis is optional)."""
    db_ok, redis_ok = await _database_ok(), await _redis_ok()
    body = {"status": "ready" if db_ok else "not_ready", "database": db_ok, "redis": redis_ok}
    return JSONResponse(body, status_code=200 if db_ok else 503)


@router.get("/health")
@limiter.exempt
async def health(request: Request):
    """Detailed status for people: dependencies, config problems, pool, cache."""
    settings = get_settings()
    errors = list(request.app.state.config_errors)
    db_ok, redis_ok = await _database_ok(), await _redis_ok()
    if not db_ok:
        errors.append("Database connection failed")
    result: dict = {
        "status": "degraded" if errors else "ok",
        "version": settings.APP_VERSION,
        "database": db_ok,
        "redis": redis_ok,
        "ai_enabled": bool(settings.GROQ_API_KEY and settings.AI_ENABLED),
        "metrics": request_metrics.summary(),
        "cache": cache_stats(),
        "pool": await get_pool_status(),
    }
    if errors:
        result["config_errors"] = errors
    return result


def _metrics_authorized(request: Request) -> bool:
    expected = get_settings().METRICS_API_KEY
    if not expected:
        return False
    supplied = request.headers.get("X-Metrics-Key", "")
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        supplied = supplied or auth[7:]
    return hmac.compare_digest(supplied.encode(), expected.encode())


@router.get("/metrics", include_in_schema=False)
@limiter.exempt
async def metrics(request: Request):
    """Prometheus text format. Requires METRICS_API_KEY (X-Metrics-Key or Bearer);
    disabled when no key is configured."""
    if not get_settings().METRICS_API_KEY:
        return JSONResponse(
            {"detail": "Metrics are disabled: set METRICS_API_KEY."}, status_code=404
        )
    if not _metrics_authorized(request):
        return JSONResponse({"detail": "Forbidden"}, status_code=403)
    stats = cache_stats()
    cache_lines = [
        "# HELP cache_hits_total Redis cache hits.",
        "# TYPE cache_hits_total counter",
        f"cache_hits_total {stats['hits']}",
        "# HELP cache_misses_total Redis cache misses.",
        "# TYPE cache_misses_total counter",
        f"cache_misses_total {stats['misses']}",
        "# HELP cache_available Whether Redis is reachable (1/0).",
        "# TYPE cache_available gauge",
        f"cache_available {1 if stats['available'] else 0}",
    ]
    return PlainTextResponse(
        request_metrics.prometheus() + "\n".join(cache_lines) + "\n",
        media_type="text/plain; version=0.0.4",
    )

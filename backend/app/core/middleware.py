"""Pure ASGI middleware (no BaseHTTPMiddleware: no per-request task, streaming-safe)."""

from __future__ import annotations

import logging
import time
import uuid
from collections import defaultdict
from typing import Dict, Tuple

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger("issuecompass.http")

# Prometheus histogram buckets (seconds)
BUCKETS = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)


class RequestMetrics:
    """In-process request counters and latency histograms, per route template."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.requests: Dict[Tuple[str, str, int], int] = defaultdict(int)
        self.bucket_counts: Dict[Tuple[str, str], list[int]] = defaultdict(
            lambda: [0] * len(BUCKETS)
        )
        self.duration_sum: Dict[Tuple[str, str], float] = defaultdict(float)
        self.duration_count: Dict[Tuple[str, str], int] = defaultdict(int)
        self.in_flight = 0

    def observe(self, method: str, route: str, status: int, seconds: float) -> None:
        self.requests[(method, route, status)] += 1
        key = (method, route)
        self.duration_sum[key] += seconds
        self.duration_count[key] += 1
        counts = self.bucket_counts[key]
        for i, bound in enumerate(BUCKETS):
            if seconds <= bound:
                counts[i] += 1

    def summary(self) -> dict:
        total = sum(self.requests.values())
        seconds = sum(self.duration_sum.values())
        return {
            "total_requests": total,
            "avg_duration_seconds": round(seconds / total, 4) if total else 0.0,
            "in_flight": self.in_flight,
            "errors_5xx": sum(n for (_, _, s), n in self.requests.items() if s >= 500),
        }

    def prometheus(self) -> str:
        lines = [
            "# HELP http_requests_total HTTP requests by method, route and status.",
            "# TYPE http_requests_total counter",
        ]
        for (method, route, status), n in sorted(self.requests.items()):
            lines.append(
                f'http_requests_total{{method="{method}",route="{route}",status="{status}"}} {n}'
            )
        lines += [
            "# HELP http_request_duration_seconds Request latency.",
            "# TYPE http_request_duration_seconds histogram",
        ]
        for (method, route), counts in sorted(self.bucket_counts.items()):
            labels = f'method="{method}",route="{route}"'
            for bound, n in zip(BUCKETS, counts):
                lines.append(f'http_request_duration_seconds_bucket{{{labels},le="{bound}"}} {n}')
            lines.append(
                f'http_request_duration_seconds_bucket{{{labels},le="+Inf"}} {self.duration_count[(method, route)]}'
            )
            lines.append(
                f"http_request_duration_seconds_sum{{{labels}}} {self.duration_sum[(method, route)]:.6f}"
            )
            lines.append(
                f"http_request_duration_seconds_count{{{labels}}} {self.duration_count[(method, route)]}"
            )
        lines += [
            "# HELP http_requests_in_flight Requests currently being handled.",
            "# TYPE http_requests_in_flight gauge",
            f"http_requests_in_flight {self.in_flight}",
        ]
        return "\n".join(lines) + "\n"


metrics = RequestMetrics()


def _route_template(scope: Scope) -> str:
    route = scope.get("route")
    path = getattr(route, "path", None)
    return path or "unmatched"


class RequestContextMiddleware:
    """Request id, access log line and metrics for every HTTP request."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = dict(scope.get("headers") or []).get(b"x-request-id", b"").decode("latin-1")
        request_id = incoming[:64] if incoming else uuid.uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id
        start = time.perf_counter()
        status_holder = {"status": 500}
        metrics.in_flight += 1

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                status_holder["status"] = message["status"]
                MutableHeaders(scope=message)["X-Request-ID"] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            metrics.in_flight -= 1
            duration = time.perf_counter() - start
            route = _route_template(scope)
            metrics.observe(scope["method"], route, status_holder["status"], duration)
            logger.info(
                "[%s] %s %s %d %.3fs",
                request_id,
                scope["method"],
                scope["path"],
                status_holder["status"],
                duration,
            )


SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    # JSON API: nothing should ever be rendered or framed from it.
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
}
# Swagger UI loads scripts/styles from a CDN, so the API's strict CSP is
# skipped for the docs pages.
_DOCS_PATHS = ("/docs", "/redoc", "/openapi.json")


class SecurityHeadersMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        is_docs = scope["path"].startswith(_DOCS_PATHS)

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    if is_docs and name == "Content-Security-Policy":
                        continue
                    headers.setdefault(name, value)
            await send(message)

        await self.app(scope, receive, send_wrapper)

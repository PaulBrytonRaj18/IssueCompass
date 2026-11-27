"""ARQ job queue client for the web process.

The web app only enqueues jobs; the ARQ worker (app.worker) runs them.
"""

import logging
from typing import Any, Optional

from arq import create_pool
from arq.connections import ArqRedis

from app.core.config import get_settings

logger = logging.getLogger(__name__)

_pool: Optional[ArqRedis] = None


class QueueUnavailableError(Exception):
    """Redis could not be reached, so the job was not enqueued."""


async def enqueue(function: str, *args: Any, **kwargs: Any) -> str:
    """Enqueue an ARQ job and return its id."""
    global _pool
    from app.worker import redis_settings_from_url

    try:
        if _pool is None:
            _pool = await create_pool(redis_settings_from_url(get_settings().REDIS_URL))
        job = await _pool.enqueue_job(function, *args, **kwargs)
    except Exception as exc:
        logger.error("Could not enqueue %s: %s", function, exc)
        raise QueueUnavailableError(str(exc)) from exc
    if job is None:  # a job with the same id is already queued
        raise QueueUnavailableError("job already queued")
    return job.job_id


async def close_queue() -> None:
    global _pool
    if _pool is not None:
        await _pool.aclose()
        _pool = None

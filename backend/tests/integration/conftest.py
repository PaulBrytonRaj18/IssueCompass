"""Fixtures for integration tests against a real PostgreSQL + pgvector.

Run:
    INTEGRATION_DATABASE_URL=postgresql://user:pw@localhost:5432/db \\
        python -m pytest tests/integration

The database is migrated with Alembic once per session and every table is
truncated before each test. GitHub and the job queue are always mocked.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

INTEGRATION_DB = os.environ.get("INTEGRATION_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(not INTEGRATION_DB, reason="INTEGRATION_DATABASE_URL not set")


def pytest_collection_modifyitems(config, items):
    if INTEGRATION_DB:
        return
    skip = pytest.mark.skip(reason="INTEGRATION_DATABASE_URL not set")
    for item in items:
        if "integration" in str(item.fspath):
            item.add_marker(skip)


@pytest.fixture(scope="session", autouse=True)
def migrated_database():
    if not INTEGRATION_DB:
        yield
        return
    backend = Path(__file__).resolve().parents[2]
    env = {**os.environ, "DATABASE_URL": INTEGRATION_DB, "DB_SSL_MODE": "disable"}
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"], cwd=backend, env=env, check=True
    )
    yield


@pytest.fixture(autouse=True)
async def clean_tables():
    if not INTEGRATION_DB:
        yield
        return
    from app.core.database import AsyncSessionLocal
    from sqlalchemy import text

    async with AsyncSessionLocal() as db:
        await db.execute(
            text("TRUNCATE saved_issues, issues, repositories, users RESTART IDENTITY CASCADE")
        )
        await db.commit()
    yield

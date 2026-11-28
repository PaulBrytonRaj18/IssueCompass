"""Session lifecycle on a real database: rotation, reuse detection, logout."""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.core import security
from app.core.database import AsyncSessionLocal
from app.models.models import AuthSession, RefreshToken, User
from fastapi.testclient import TestClient
from sqlalchemy import select, update

PROFILE = {"id": 777, "login": "octo", "name": "Octo", "public_repos": 3, "followers": 1}


@pytest.fixture
def api():
    from main import app

    with TestClient(app) as client:
        yield client


def sign_in(api):
    with patch(
        "app.routes.auth.github_service.verify_oauth_token", new=AsyncMock(return_value=PROFILE)
    ):
        resp = api.post("/api/v1/auth/github/callback", json={"github_access_token": "gho_x"})
    assert resp.status_code == 200, resp.text
    return resp.json()


def me(api, access):
    return api.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {access}"})


class TestSessionLifecycle:
    def test_sign_in_returns_working_tokens(self, api):
        tokens = sign_in(api)
        assert tokens["expires_in"] == 900
        assert me(api, tokens["access_token"]).json()["github_username"] == "octo"

    async def test_refresh_token_stored_only_as_hash(self, api):
        tokens = sign_in(api)
        async with AsyncSessionLocal() as db:
            stored = (await db.execute(select(RefreshToken.token_hash))).scalars().all()
        assert stored == [security.hash_token(tokens["refresh_token"])]
        assert tokens["refresh_token"] not in stored

    def test_refresh_rotates(self, api):
        first = sign_in(api)
        second = api.post(
            "/api/v1/auth/refresh", json={"refresh_token": first["refresh_token"]}
        ).json()
        assert second["refresh_token"] != first["refresh_token"]
        assert me(api, second["access_token"]).status_code == 200
        third = api.post("/api/v1/auth/refresh", json={"refresh_token": second["refresh_token"]})
        assert third.status_code == 200

    def test_parallel_refresh_within_grace_is_allowed(self, api):
        first = sign_in(api)
        a = api.post("/api/v1/auth/refresh", json={"refresh_token": first["refresh_token"]})
        b = api.post("/api/v1/auth/refresh", json={"refresh_token": first["refresh_token"]})
        assert a.status_code == 200 and b.status_code == 200
        assert me(api, b.json()["access_token"]).status_code == 200

    async def test_replay_after_grace_revokes_session(self, api):
        first = sign_in(api)
        second = api.post(
            "/api/v1/auth/refresh", json={"refresh_token": first["refresh_token"]}
        ).json()
        # Pretend the first token was used long ago, then replay it.
        async with AsyncSessionLocal() as db:
            await db.execute(
                update(RefreshToken)
                .where(RefreshToken.token_hash == security.hash_token(first["refresh_token"]))
                .values(used_at=datetime.now(timezone.utc) - timedelta(minutes=5))
            )
            await db.commit()

        replay = api.post("/api/v1/auth/refresh", json={"refresh_token": first["refresh_token"]})
        assert replay.status_code == 401
        # The whole session is gone: the legitimate newer tokens stop working too.
        assert me(api, second["access_token"]).status_code == 401
        later = api.post("/api/v1/auth/refresh", json={"refresh_token": second["refresh_token"]})
        assert later.status_code == 401
        async with AsyncSessionLocal() as db:
            session = (await db.execute(select(AuthSession))).scalar_one()
        assert session.revoked_reason == "refresh_token_reuse"

    def test_logout_revokes_access_and_refresh(self, api):
        tokens = sign_in(api)
        assert (
            api.post(
                "/api/v1/auth/logout", json={"refresh_token": tokens["refresh_token"]}
            ).status_code
            == 204
        )
        assert me(api, tokens["access_token"]).status_code == 401
        resp = api.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
        assert resp.status_code == 401

    def test_logout_is_per_session(self, api):
        laptop = sign_in(api)
        phone = sign_in(api)
        api.post("/api/v1/auth/logout", json={"refresh_token": laptop["refresh_token"]})
        assert me(api, laptop["access_token"]).status_code == 401
        assert me(api, phone["access_token"]).status_code == 200

    async def test_expired_refresh_token_rejected(self, api):
        tokens = sign_in(api)
        async with AsyncSessionLocal() as db:
            await db.execute(
                update(RefreshToken).values(
                    expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)
                )
            )
            await db.commit()
        resp = api.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
        assert resp.status_code == 401

    async def test_deleting_user_removes_sessions(self, api):
        sign_in(api)
        async with AsyncSessionLocal() as db:
            await db.delete((await db.execute(select(User))).scalar_one())
            await db.commit()
            assert (await db.execute(select(AuthSession))).first() is None

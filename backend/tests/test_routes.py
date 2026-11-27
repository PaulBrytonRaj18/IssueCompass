"""Route integration tests with mocked database."""

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.database import get_db
from app.models.models import User
from app.routes.auth import create_access_token
from fastapi.testclient import TestClient


def _make_mock_user(user_id: int = 1) -> MagicMock:
    """Create a mock User instance that can pass Pydantic validation."""
    user = MagicMock(spec=User)
    user.id = user_id
    user.github_id = 12345
    user.github_username = "testuser"
    user.github_avatar_url = "https://avatars.githubusercontent.com/u/12345"
    user.github_name = "Test User"
    user.github_bio = "A test user"
    user.github_location = None
    user.github_blog = None
    user.email = "test@example.com"
    user.public_repos = 10
    user.followers = 5
    user.skill_json = None
    user.skill_vector = None
    user.skill_last_updated = None
    user.created_at = datetime(2025, 1, 1)
    user.last_login = None
    user.saved_issues = []
    return user


def _make_mock_session():
    """Create a mock async session."""
    session = AsyncMock()

    async def execute_side_effect(*args, **kwargs):
        result = MagicMock()
        result.scalar_one_or_none.return_value = _make_mock_user()
        result.scalar.return_value = 0
        result.fetchall.return_value = []
        return result

    session.execute = AsyncMock(side_effect=execute_side_effect)
    session.add = MagicMock()
    session.commit = AsyncMock(return_value=None)
    session.refresh = AsyncMock(
        side_effect=lambda obj: (
            setattr(obj, "id", 1) or setattr(obj, "created_at", datetime(2025, 1, 1))
        )
    )
    session.close = AsyncMock()
    return session


@pytest.fixture
def client():
    """TestClient with mocked DB init and overridden DB dependency."""
    mock_session = _make_mock_session()

    async def override_get_db():
        yield mock_session

    from main import app

    app.dependency_overrides[get_db] = override_get_db

    with TestClient(app) as c:
        yield c

    app.dependency_overrides.clear()


class TestHealthEndpoints:
    def test_root(self, client):
        resp = client.get("/")
        assert resp.status_code == 200
        data = resp.json()
        assert data["name"] == "IssueCompass API"
        assert data["status"] == "running"

    def test_health(self, client):
        resp = client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] in ("ok", "degraded")
        assert "database" in data
        assert "redis" in data
        assert "ai_enabled" in data
        assert "metrics" in data
        assert "cache" in data

    def test_health_db_check(self, client):
        """Health endpoint should include database connectivity check."""
        resp = client.get("/health")
        assert resp.status_code == 200
        assert isinstance(resp.json().get("database"), bool)


class TestAuthEndpoints:
    GITHUB_PROFILE = {
        "id": 12345,
        "login": "testuser",
        "avatar_url": "https://avatars.githubusercontent.com/u/12345",
        "name": "Test User",
        "bio": "A test user",
        "email": "test@example.com",
        "public_repos": 10,
        "followers": 5,
    }

    @patch("app.routes.auth.github_service.verify_oauth_token", new_callable=AsyncMock)
    def test_github_callback_returns_token(self, mock_verify, client):
        mock_verify.return_value = self.GITHUB_PROFILE
        resp = client.post(
            "/api/v1/auth/github/callback", json={"github_access_token": "gho_valid"}
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert "access_token" in data
        assert data["token_type"] == "bearer"
        mock_verify.assert_awaited_once_with("gho_valid")

    @patch("app.routes.auth.github_service.verify_oauth_token", new_callable=AsyncMock)
    def test_github_callback_sets_cookie(self, mock_verify, client):
        """HttpOnly cookie should be set on successful auth."""
        mock_verify.return_value = self.GITHUB_PROFILE
        resp = client.post(
            "/api/v1/auth/github/callback", json={"github_access_token": "gho_valid"}
        )
        assert resp.status_code == 200
        set_cookie = resp.headers.get("set-cookie", "")
        assert "ic_token=" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "SameSite=" in set_cookie

    def test_github_callback_rejects_client_supplied_identity(self, client):
        """A body claiming a GitHub id, with no token, must not log anyone in."""
        resp = client.post(
            "/api/v1/auth/github/callback",
            json={"github_id": 12345, "github_username": "testuser"},
        )
        assert resp.status_code == 422
        assert "set-cookie" not in resp.headers
        assert "token_type" not in resp.text

    @patch("app.routes.auth.github_service.verify_oauth_token", new_callable=AsyncMock)
    def test_github_callback_rejects_invalid_token(self, mock_verify, client):
        from app.services.github_service import InvalidGitHubTokenError

        mock_verify.side_effect = InvalidGitHubTokenError("bad")
        resp = client.post(
            "/api/v1/auth/github/callback", json={"github_access_token": "gho_forged"}
        )
        assert resp.status_code == 401
        assert "access_token" not in resp.json()

    @patch("app.routes.auth.github_service.verify_oauth_token", new_callable=AsyncMock)
    def test_github_callback_github_outage_returns_502(self, mock_verify, client):
        mock_verify.side_effect = RuntimeError("connection reset")
        resp = client.post(
            "/api/v1/auth/github/callback", json={"github_access_token": "gho_valid"}
        )
        assert resp.status_code == 502

    def test_auth_state_endpoint_removed(self, client):
        assert client.get("/api/v1/auth/state").status_code == 404

    def test_get_me_without_token_returns_401(self, client):
        resp = client.get("/api/v1/auth/me")
        assert resp.status_code == 401

    def test_get_me_with_invalid_token_returns_401(self, client):
        resp = client.get(
            "/api/v1/auth/me",
            headers={"Authorization": "Bearer invalid_token_here"},
        )
        assert resp.status_code == 401

    def test_get_me_with_valid_token(self, client):
        token = create_access_token({"sub": "1"})
        resp = client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200, resp.text

    def test_get_me_with_cookie(self, client):
        """Auth should work via HttpOnly cookie."""
        token = create_access_token({"sub": "1"})
        client.cookies.set("ic_token", token)
        resp = client.get("/api/v1/auth/me")
        assert resp.status_code == 200, resp.text

    def test_refresh_token(self, client):
        token = create_access_token({"sub": "1"})
        resp = client.post(
            "/api/v1/auth/refresh",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert "access_token" in data
        assert data["token_type"] == "bearer"

    def test_refresh_token_sets_cookie(self, client):
        token = create_access_token({"sub": "1"})
        resp = client.post(
            "/api/v1/auth/refresh",
            headers={"Authorization": f"Bearer {token}"},
        )
        set_cookie = resp.headers.get("set-cookie", "")
        assert "ic_token=" in set_cookie


class TestIssuesEndpoints:
    def test_get_matches_without_token_returns_401(self, client):
        resp = client.get("/api/v1/issues/matches")
        assert resp.status_code == 401

    def test_get_matches_with_valid_token(self, client):
        token = create_access_token({"sub": "1"})
        resp = client.get(
            "/api/v1/issues/matches",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200, resp.text

    def test_stats(self, client):
        resp = client.get("/api/v1/issues/stats")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert "total_users" in data
        assert "total_issues_indexed" in data
        assert "total_repos_indexed" in data

    def test_search_requires_query(self, client):
        resp = client.get("/api/v1/issues/smart-search")
        assert resp.status_code == 422

    def test_save_issue_requires_auth(self, client):
        resp = client.post("/api/v1/issues/save/1")
        assert resp.status_code == 401

    def test_save_issue_not_found(self, client):
        """When issue doesn't exist, should return 404."""
        mock_session = AsyncMock()
        user_result = MagicMock()
        user_result.scalar_one_or_none.return_value = _make_mock_user()
        none_result = MagicMock()
        none_result.scalar_one_or_none.return_value = None

        mock_session.execute = AsyncMock(side_effect=[user_result, none_result])
        mock_session.add = MagicMock()
        mock_session.commit = AsyncMock()
        mock_session.close = AsyncMock()

        async def override_get_db():
            yield mock_session

        from main import app

        app.dependency_overrides[get_db] = override_get_db
        token = create_access_token({"sub": "1"})
        resp = client.post(
            "/api/v1/issues/save/1",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 404, resp.text
        app.dependency_overrides.clear()


class TestGitHubEndpoints:
    def test_analyze_without_token_returns_401(self, client):
        resp = client.post("/api/v1/github/analyze/testuser")
        assert resp.status_code == 401

    @patch("app.routes.github.github_service.fetch_user_repos")
    def test_analyze_profile(self, mock_fetch_repos, client):
        mock_fetch_repos.return_value = [
            {
                "name": "my-project",
                "language": "Python",
                "topics": ["api", "web"],
                "stargazers_count": 10,
                "fork": False,
            },
        ]
        token = create_access_token({"sub": "1"})
        resp = client.post(
            "/api/v1/github/analyze/testuser",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200, resp.text

    def test_analyze_other_users_profile_forbidden(self, client):
        token = create_access_token({"sub": "1"})
        resp = client.post(
            "/api/v1/github/analyze/someoneelse",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 403

    def test_get_fingerprint_without_token_returns_401(self, client):
        resp = client.get("/api/v1/github/fingerprint")
        assert resp.status_code == 401

    def test_get_github_user_public(self, client):
        with patch("app.routes.github.github_service.fetch_user") as mock_fetch:
            mock_fetch.return_value = {"login": "testuser", "id": 12345}
            resp = client.get("/api/v1/github/user/testuser")
            assert resp.status_code == 200

    def test_get_github_user_not_found(self, client):
        with patch("app.routes.github.github_service.fetch_user") as mock_fetch:
            mock_fetch.return_value = None
            resp = client.get("/api/v1/github/user/nonexistent")
            assert resp.status_code == 404


class TestMetricsEndpoint:
    def test_metrics_public_when_no_key_set(self, client):
        resp = client.get("/metrics")
        assert resp.status_code == 200

    def test_metrics_with_key(self, client):
        with patch("main.settings.METRICS_API_KEY", "secret123"):
            from main import app

            with TestClient(app) as c:
                resp = c.get("/metrics", headers={"X-Metrics-Key": "secret123"})
                assert resp.status_code == 200

    def test_metrics_with_wrong_key(self, client):
        with patch("main.settings.METRICS_API_KEY", "secret123"):
            from main import app

            with TestClient(app) as c:
                resp = c.get("/metrics", headers={"X-Metrics-Key": "wrong"})
                assert resp.status_code == 403


class TestCORSMiddleware:
    def test_cors_headers(self, client):
        resp = client.options(
            "/api/v1/auth/me",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert resp.status_code == 200
        assert resp.headers.get("access-control-allow-origin") == "http://localhost:3000"


class TestSmartSearchEndpoint:
    def test_smart_search_requires_query(self, client):
        resp = client.get("/api/v1/issues/smart-search")
        assert resp.status_code == 422

    def test_smart_search_works_without_auth(self, client):
        """Smart search should work for anonymous users too."""
        resp = client.get("/api/v1/issues/smart-search?q=python+bug")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert "matches" in data
        assert "query" in data


class TestIndexEndpoint:
    def test_index_forbidden_for_non_admin(self, client):
        token = create_access_token({"sub": "1"})
        resp = client.post(
            "/api/v1/issues/index",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 403

    @patch("app.routes.issues.queue.enqueue", new_callable=AsyncMock)
    def test_index_enqueues_job_for_admin(self, mock_enqueue, client):
        from app.core.config import get_settings

        mock_enqueue.return_value = "job-123"
        settings = get_settings()
        with patch.object(settings, "ADMIN_GITHUB_USERNAMES", "TestUser"):
            token = create_access_token({"sub": "1"})
            resp = client.post(
                "/api/v1/issues/index?languages=go,Rust&languages=python",
                headers={"Authorization": f"Bearer {token}"},
            )
        assert resp.status_code == 202, resp.text
        data = resp.json()
        assert data["job_id"] == "job-123"
        assert data["languages"] == ["go", "python", "rust"]
        mock_enqueue.assert_awaited_once_with("full_index", ["go", "python", "rust"])

    @patch("app.routes.issues.queue.enqueue", new_callable=AsyncMock)
    def test_index_returns_503_when_queue_down(self, mock_enqueue, client):
        from app.core.config import get_settings
        from app.core.queue import QueueUnavailableError

        mock_enqueue.side_effect = QueueUnavailableError("down")
        with patch.object(get_settings(), "ADMIN_GITHUB_USERNAMES", "testuser"):
            token = create_access_token({"sub": "1"})
            resp = client.post(
                "/api/v1/issues/index",
                headers={"Authorization": f"Bearer {token}"},
            )
        assert resp.status_code == 503

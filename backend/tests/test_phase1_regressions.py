"""Regression tests for bugs found by running the app against real services.

Each test pins one failure that the mocked suite previously let through.
"""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest
from app.core.database import get_db
from app.core.dependencies import get_current_user, get_optional_current_user
from app.services import github_service, matching_service
from app.services.github_service import GitHubAPIError
from fastapi.testclient import TestClient

from tests.conftest import make_mock_session, make_mock_user

FINGERPRINT = {
    "languages": {"python": 0.8, "go": 0.2},
    "topics": ["fastapi"],
    "top_skills": ["python"],
    "categories": {"backend": ["python"]},
    "experience_level": "intermediate",
    "total_repos": 10,
    "total_stars_received": 3,
}


def _search_item(issue_id: int, repo: str = "octo/widgets", labels=("good first issue",)):
    """Shape of a real GitHub /search/issues item: repository_url, no repository object."""
    return {
        "id": issue_id,
        "number": issue_id % 1000,
        "title": f"Fix parser bug {issue_id}",
        "body": "Steps to reproduce...",
        "html_url": f"https://github.com/{repo}/issues/{issue_id % 1000}",
        "repository_url": f"https://api.github.com/repos/{repo}",
        "labels": [{"name": name} for name in labels],
        "comments": 2,
        "state": "open",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


def _resp(status: int, payload: dict):
    resp = MagicMock(status_code=status, headers={"X-RateLimit-Remaining": "4000"})
    resp.json = MagicMock(return_value=payload)
    resp.text = str(payload)
    return resp


@pytest.fixture
def app_client():
    from main import app

    async def override_db():
        yield make_mock_session()

    app.dependency_overrides[get_db] = override_db
    with TestClient(app) as client:
        yield app, client
    app.dependency_overrides.clear()


# ── GitHub search queries ─────────────────────────────────────────────────


class TestGitHubSearchQueries:
    async def test_global_search_includes_is_issue(self):
        """GitHub returns 422 for issue searches without is:issue."""
        mock = AsyncMock(return_value=_resp(200, {"items": [], "total_count": 0}))
        with patch.object(github_service, "_gh_request", new=mock):
            await github_service.search_issues_global(language="rust", label="help wanted")
        query = mock.call_args.kwargs["params"]["q"]
        assert "is:issue" in query
        assert "language:rust" in query

    async def test_free_text_search_adds_is_issue_once(self):
        mock = AsyncMock(return_value=_resp(200, {"items": [], "total_count": 0}))
        with patch.object(github_service, "_gh_request", new=mock):
            await github_service.search_issues_free_text("parser crash")
            await github_service.search_issues_free_text("label:bug is:issue state:open")
        first, second = (c.kwargs["params"]["q"] for c in mock.call_args_list)
        assert first.count("is:issue") == 1
        assert second.count("is:issue") == 1

    async def test_search_error_raises_instead_of_returning_empty(self):
        mock = AsyncMock(return_value=_resp(422, {"message": "Query must include 'is:issue'"}))
        with patch.object(github_service, "_gh_request", new=mock):
            with pytest.raises(GitHubAPIError) as exc:
                await github_service.search_issues_global(language="go")
        assert exc.value.status_code == 422

    def test_repo_stub_derived_from_repository_url(self):
        repo = github_service.repo_stub_from_issue(_search_item(1, "acme/rocket"), language="go")
        assert repo["full_name"] == "acme/rocket"
        assert repo["name"] == "rocket"
        assert repo["owner"]["login"] == "acme"
        assert repo["html_url"] == "https://github.com/acme/rocket"
        assert repo["language"] == "go"

    @pytest.mark.parametrize(
        "url",
        ["", "https://example.com/x", "https://api.github.com/repos/only-owner"],
    )
    def test_repo_full_name_from_bad_url(self, url):
        assert github_service.repo_full_name_from_url(url) == ""


class TestVerifyOAuthToken:
    async def test_rejected_token_raises(self):
        client = MagicMock()
        client.get = AsyncMock(return_value=_resp(401, {"message": "Bad credentials"}))
        with patch.object(github_service, "_get_client", return_value=client):
            with pytest.raises(github_service.InvalidGitHubTokenError):
                await github_service.verify_oauth_token("gho_forged")

    async def test_uses_users_token_not_server_pat(self):
        client = MagicMock()
        client.get = AsyncMock(return_value=_resp(200, {"id": 7, "login": "octo"}))
        with patch.object(github_service, "_get_client", return_value=client):
            profile = await github_service.verify_oauth_token("gho_user")
        assert profile["login"] == "octo"
        headers = client.get.call_args.kwargs["headers"]
        assert headers["Authorization"] == "Bearer gho_user"


# ── Live matching ─────────────────────────────────────────────────────────


class TestLiveMatching:
    async def test_live_fetch_restricted_to_filter_language(self):
        mock = AsyncMock(return_value={"items": [_search_item(1)]})
        with patch.object(github_service, "search_issues_free_text", new=mock):
            issues = await github_service.fetch_live_issues_for_user(FINGERPRINT, language="Go")
        queries = [c.args[0] for c in mock.call_args_list]
        assert queries and all("language:go" in q for q in queries)
        assert not any("topic:" in q for q in queries)
        assert issues[0]["_repo"]["language"] == "go"
        assert issues[0]["_repo"]["full_name"] == "octo/widgets"

    async def test_advanced_difficulty_excludes_live_results(self):
        gh = MagicMock()
        gh.fetch_live_issues_for_user = AsyncMock(return_value=[])
        result = await matching_service._get_live_matched_issues(
            FINGERPRINT, gh, filters={"difficulty": "advanced"}
        )
        assert result == []
        gh.fetch_live_issues_for_user.assert_not_called()

    async def test_help_wanted_filter_drops_unlabelled_live_issues(self):
        items = [
            _search_item(1, labels=("good first issue",)),
            _search_item(2, labels=("help wanted",)),
        ]
        for item in items:
            item["_repo"] = github_service.repo_stub_from_issue(item, language="python")
        gh = MagicMock()
        gh.fetch_live_issues_for_user = AsyncMock(return_value=items)
        result = await matching_service._get_live_matched_issues(
            FINGERPRINT, gh, filters={"is_help_wanted": True}
        )
        assert [m["issue"]["github_id"] for m in result] == [2]
        assert gh.fetch_live_issues_for_user.call_args.kwargs["labels"] == ["help wanted"]

    def test_cache_key_varies_by_user_and_filters(self):
        base = matching_service._fingerprint_cache_key(FINGERPRINT, user_id=1, filters={})
        assert base != matching_service._fingerprint_cache_key(FINGERPRINT, user_id=2, filters={})
        assert base != matching_service._fingerprint_cache_key(
            FINGERPRINT, user_id=1, filters={"language": "go"}
        )

    def test_matches_route_serialises_live_results(self, app_client):
        """Live results have no DB id; the response previously failed validation (500)."""
        app, client = app_client
        user = make_mock_user()
        user.skill_json = FINGERPRINT
        app.dependency_overrides[get_current_user] = lambda: user
        items = []
        for i in (11, 12):
            item = _search_item(i)
            item["_repo"] = github_service.repo_stub_from_issue(item, language="python")
            items.append(item)
        with patch.object(
            github_service, "fetch_live_issues_for_user", new=AsyncMock(return_value=items)
        ):
            resp = client.get("/api/v1/issues/matches")
        assert resp.status_code == 200, resp.text
        matches = resp.json()["matches"]
        assert len(matches) == 2
        assert all(m["issue"]["id"] is None and m["is_live_result"] for m in matches)
        assert matches[0]["issue"]["repository"]["full_name"] == "octo/widgets"


# ── Smart search ──────────────────────────────────────────────────────────


class TestSmartSearchVectorUser:
    def test_signed_in_user_with_numpy_vector(self, app_client):
        """pgvector returns numpy arrays; `if user.skill_vector` raised ValueError (500)."""
        app, client = app_client
        user = make_mock_user()
        user.skill_json = FINGERPRINT
        user.skill_vector = np.ones(128, dtype=np.float32)
        app.dependency_overrides[get_optional_current_user] = lambda: user
        with patch.object(
            github_service, "search_issues_free_text", new=AsyncMock(return_value={"items": []})
        ):
            resp = client.get("/api/v1/issues/smart-search", params={"q": "python parser"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["personalized"] is True


class TestSmartSearchGitHubFallback:
    def test_fallback_results_are_scored_for_signed_in_user(self, app_client):
        """Unsaved Repository objects had forks=None, so scoring raised TypeError (500)."""
        app, client = app_client
        user = make_mock_user()
        user.skill_json = FINGERPRINT
        user.skill_vector = np.ones(128, dtype=np.float32)
        app.dependency_overrides[get_optional_current_user] = lambda: user
        payload = {"items": [_search_item(21), _search_item(22, "acme/rocket")]}
        with patch.object(
            github_service, "search_issues_free_text", new=AsyncMock(return_value=payload)
        ):
            resp = client.get("/api/v1/issues/smart-search", params={"q": "parser"})
        assert resp.status_code == 200, resp.text
        matches = resp.json()["matches"]
        assert len(matches) == 2
        assert {m["issue"]["repository"]["full_name"] for m in matches} == {
            "octo/widgets",
            "acme/rocket",
        }

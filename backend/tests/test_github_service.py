"""GitHub service tests — all external calls are mocked."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.services.github_service import (
    close_client,
    fetch_live_issues_for_user,
    fetch_user,
    fetch_user_repos,
    search_issues_global,
)


@pytest.mark.asyncio
async def test_search_issues_global_returns_dict():
    fake_headers = {"X-RateLimit-Remaining": "100"}
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.headers = fake_headers
    mock_response.json = MagicMock(return_value={"items": [], "total_count": 0})

    with patch(
        "app.services.github_service._gh_request", new=AsyncMock(return_value=mock_response)
    ):
        result = await search_issues_global(language="python", label="good first issue")
        assert isinstance(result, dict)
        assert "items" in result


@pytest.mark.asyncio
async def test_fetch_user_not_found():
    mock_response = MagicMock()
    mock_response.status_code = 404
    mock_response.headers = {}

    with patch(
        "app.services.github_service._gh_request", new=AsyncMock(return_value=mock_response)
    ):
        result = await fetch_user("nonexistent-user-that-does-not-exist")
        assert result is None


@pytest.mark.asyncio
async def test_fetch_user_returns_dict():
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.headers = {"X-RateLimit-Remaining": "100"}
    mock_response.json = MagicMock(return_value={"login": "testuser", "id": 1, "public_repos": 5})

    with patch(
        "app.services.github_service._gh_request", new=AsyncMock(return_value=mock_response)
    ):
        result = await fetch_user("testuser")
        assert result is not None
        assert result["login"] == "testuser"


@pytest.mark.asyncio
async def test_fetch_user_repos_returns_list():
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.headers = {"X-RateLimit-Remaining": "100"}
    mock_response.json = MagicMock(return_value=[{"name": "repo1", "fork": False}])

    with patch(
        "app.services.github_service._gh_request", new=AsyncMock(return_value=mock_response)
    ):
        result = await fetch_user_repos("testuser")
        assert isinstance(result, list)


@pytest.mark.asyncio
async def test_close_client_does_not_raise():
    await close_client()


class TestFetchLiveIssuesForUser:
    """Tests for the new live-fetch function."""

    async def test_empty_skill_json_returns_empty_list(self):
        result = await fetch_live_issues_for_user({})
        assert result == []

    async def test_query_count_capped_at_max_queries(self, monkeypatch):
        call_count = {"n": 0}

        async def fake_search(q, per_page=15, page=1):
            call_count["n"] += 1
            return {"items": []}

        monkeypatch.setattr(
            "app.services.github_service.search_issues_free_text",
            fake_search,
        )

        skill_json = {
            "languages": {"python": 0.4, "typescript": 0.3, "rust": 0.2, "go": 0.1},
            "topics": ["api", "web"],
            "top_skills": [],
        }
        await fetch_live_issues_for_user(skill_json, max_queries=6)
        assert call_count["n"] <= 6

    async def test_deduplication_by_github_id(self, monkeypatch):
        duplicate_issue = {
            "id": 9999,
            "title": "Duplicate",
            "repository": {"language": "Python", "topics": []},
        }

        async def fake_search(q, per_page=15, page=1):
            return {"items": [duplicate_issue]}

        monkeypatch.setattr(
            "app.services.github_service.search_issues_free_text",
            fake_search,
        )

        skill_json = {"languages": {"python": 0.8}, "topics": [], "top_skills": []}
        result = await fetch_live_issues_for_user(skill_json)
        ids = [r["id"] for r in result]
        assert ids.count(9999) == 1

    async def test_low_rate_limit_skips_fetch(self, monkeypatch):
        # 1 search request left, but a python fingerprint needs 2 queries.
        monkeypatch.setattr(
            "app.services.github_service._gh_rate_remaining",
            {"search": 1, "core": 5000},
        )
        search_mock = []

        async def fake_search(q, per_page=15, page=1):
            search_mock.append(True)
            return {"items": []}

        monkeypatch.setattr(
            "app.services.github_service.search_issues_free_text",
            fake_search,
        )

        skill_json = {"languages": {"python": 1.0}, "topics": [], "top_skills": []}
        result = await fetch_live_issues_for_user(skill_json)
        assert result == []
        assert len(search_mock) == 0


class TestRateLimitBuckets:
    async def test_normal_search_budget_does_not_skip_live_fetch(self, monkeypatch):
        """Authenticated search allows 30/min; 25 left must not disable live results."""
        monkeypatch.setattr(
            "app.services.github_service._gh_rate_remaining", {"search": 25, "core": 4000}
        )
        calls = []

        async def fake_search(q, per_page=15, page=1):
            calls.append(q)
            return {"items": []}

        monkeypatch.setattr("app.services.github_service.search_issues_free_text", fake_search)
        await fetch_live_issues_for_user({"languages": {"python": 1.0}, "topics": []})
        assert len(calls) == 2

    async def test_buckets_tracked_separately(self, monkeypatch):
        from app.services import github_service

        monkeypatch.setattr(github_service, "_gh_rate_remaining", {})
        monkeypatch.setattr(github_service, "_gh_rate_limit", {})
        search_resp = MagicMock(
            status_code=200,
            headers={
                "X-RateLimit-Remaining": "28",
                "X-RateLimit-Limit": "30",
                "X-RateLimit-Resource": "search",
            },
        )
        core_resp = MagicMock(
            status_code=200,
            headers={
                "X-RateLimit-Remaining": "4990",
                "X-RateLimit-Limit": "5000",
                "X-RateLimit-Resource": "core",
            },
        )
        client = MagicMock()
        client.request = AsyncMock(side_effect=[search_resp, core_resp])
        monkeypatch.setattr(github_service, "_get_client", lambda: client)
        await github_service._gh_request("GET", "https://api.github.com/search/issues")
        await github_service._gh_request("GET", "https://api.github.com/users/x")
        assert github_service.rate_remaining("search") == 28
        assert github_service.rate_remaining("core") == 4990

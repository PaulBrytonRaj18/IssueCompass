"""Batched repository metadata and issue-state fetching."""

from unittest.mock import AsyncMock, MagicMock, patch

from app.services import github_service as gh


def _resp(status, payload):
    r = MagicMock(status_code=status, headers={})
    r.json = MagicMock(return_value=payload)
    r.text = str(payload)
    return r


GQL_REPO = {
    "databaseId": 4242,
    "nameWithOwner": "acme/rocket",
    "description": "Rockets",
    "url": "https://github.com/acme/rocket",
    "stargazerCount": 1200,
    "forkCount": 80,
    "isArchived": False,
    "pushedAt": "2026-11-20T10:00:00Z",
    "primaryLanguage": {"name": "Rust"},
    "repositoryTopics": {"nodes": [{"topic": {"name": "cli"}}]},
}

# Shape of GET /repos/{owner}/{repo} (trimmed real response)
REST_REPO = {
    "id": 1234226710,
    "full_name": "PaulBrytonRaj18/IssueCompass",
    "name": "IssueCompass",
    "owner": {"login": "PaulBrytonRaj18"},
    "description": None,
    "html_url": "https://github.com/PaulBrytonRaj18/IssueCompass",
    "stargazers_count": 2,
    "forks_count": 0,
    "archived": False,
    "pushed_at": "2026-11-27T17:37:20Z",
    "language": "Python",
    "topics": [],
}


class TestFetchRepositories:
    async def test_graphql_batch(self):
        mock = AsyncMock(return_value=_resp(200, {"data": {"r0": GQL_REPO, "r1": None}}))
        with patch.object(gh, "_gh_request", new=mock):
            result = await gh.fetch_repositories(["acme/rocket", "gone/repo"])
        assert mock.await_count == 1  # one request for the batch
        query = mock.call_args.kwargs["json"]["query"]
        assert 'repository(owner: "acme", name: "rocket")' in query
        meta = result["acme/rocket"]
        assert meta["github_id"] == 4242 and meta["stars"] == 1200 and meta["forks"] == 80
        assert meta["primary_language"] == "Rust" and meta["topics"] == ["cli"]
        assert "gone/repo" not in result

    async def test_names_are_escaped_in_query(self):
        mock = AsyncMock(return_value=_resp(200, {"data": {"r0": None}}))
        with patch.object(gh, "_gh_request", new=mock):
            await gh.fetch_repositories(['ev"il/re\\po'])
        assert 'owner: "ev\\"il"' in mock.call_args.kwargs["json"]["query"]

    async def test_falls_back_to_rest_when_graphql_unavailable(self):
        async def fake(method, url, **kw):
            if url.endswith("/graphql"):
                return _resp(403, {"message": "GraphQL is not available"})
            return _resp(200, REST_REPO)

        with patch.object(gh, "_gh_request", new=AsyncMock(side_effect=fake)):
            result = await gh.fetch_repositories(["PaulBrytonRaj18/IssueCompass"])
        meta = result["PaulBrytonRaj18/IssueCompass"]
        assert meta["github_id"] == 1234226710
        assert meta["primary_language"] == "Python"

    async def test_batches_of_forty(self):
        data = {f"r{i}": None for i in range(gh.GRAPHQL_BATCH)}
        mock = AsyncMock(return_value=_resp(200, {"data": data}))
        with patch.object(gh, "_gh_request", new=mock):
            await gh.fetch_repositories([f"o/r{i}" for i in range(gh.GRAPHQL_BATCH + 1)])
        assert mock.await_count == 2


class TestFetchIssueStates:
    async def test_graphql_states(self):
        data = {
            "r0": {
                "i1": {
                    "state": "CLOSED",
                    "updatedAt": "2026-11-01T00:00:00Z",
                    "comments": {"totalCount": 4},
                    "labels": {"nodes": [{"name": "bug"}]},
                },
                "i2": None,
            }
        }
        with patch.object(
            gh, "_gh_request", new=AsyncMock(return_value=_resp(200, {"data": data}))
        ):
            result = await gh.fetch_issue_states([("acme/rocket", 1), ("acme/rocket", 2)])
        assert result[("acme/rocket", 1)]["state"] == "closed"
        assert result[("acme/rocket", 1)]["comments"] == 4
        assert result[("acme/rocket", 2)] is None  # deleted / inaccessible

    async def test_rest_fallback_and_transient_errors(self):
        async def fake(method, url, **kw):
            if url.endswith("/graphql"):
                return _resp(502, {"message": "bad gateway"})
            if url.endswith("/issues/1"):
                return _resp(
                    200, {"state": "open", "comments": 1, "updated_at": None, "labels": []}
                )
            if url.endswith("/issues/2"):
                return _resp(404, {"message": "Not Found"})
            return _resp(500, {"message": "boom"})

        with patch.object(gh, "_gh_request", new=AsyncMock(side_effect=fake)):
            result = await gh.fetch_issue_states([("a/b", 1), ("a/b", 2), ("a/b", 3)])
        assert result[("a/b", 1)]["state"] == "open"
        assert result[("a/b", 2)] is None
        assert ("a/b", 3) not in result  # unknown: retried next run, never marked closed

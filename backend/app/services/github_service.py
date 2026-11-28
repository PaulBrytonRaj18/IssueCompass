"""
GitHub REST API client with Redis-backed caching.

Every external HTTP call to GitHub is automatically cached via Redis,
reducing API consumption and improving response latency.
"""

import asyncio
import hashlib
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx

from app.core.cache import cache_get_with_stale
from app.core.config import get_settings
from app.core.http import LoopLocalClient
from app.services import taxonomy

logger = logging.getLogger(__name__)

settings = get_settings()

HEADERS = {
    "Authorization": f"token {settings.GITHUB_TOKEN}",
    "Accept": "application/vnd.github.v3+json",
    "X-GitHub-Api-Version": "2022-11-28",
}

# Shared HTTPX client for connection reuse
_http = LoopLocalClient(
    lambda: httpx.AsyncClient(
        timeout=15.0,
        limits=httpx.Limits(max_keepalive_connections=5, max_connections=10),
    )
)
# Remaining requests per GitHub rate-limit bucket ("core", "search", ...).
# GitHub reports each bucket separately (X-RateLimit-Resource); authenticated
# search allows only 30 requests/minute, so one shared counter would mix them up.
_gh_rate_remaining: Dict[str, int] = {}
_gh_rate_limit: Dict[str, int] = {}
_gh_rate_reset: Dict[str, float] = {}  # unix time when the bucket refills


def _bucket_for(url: str) -> str:
    return "search" if "/search/" in url else "core"


def rate_remaining(bucket: str) -> Optional[int]:
    """Last known remaining requests for a bucket; None if unknown or its window has reset.

    Without the reset check, a recorded 0 would block live fetching forever,
    since skipping requests means the counter is never refreshed.
    """
    reset_at = _gh_rate_reset.get(bucket)
    if reset_at is not None and time.time() >= reset_at:
        _gh_rate_remaining.pop(bucket, None)
        _gh_rate_reset.pop(bucket, None)
        return None
    return _gh_rate_remaining.get(bucket)


# Limit concurrent live-fetch queries per request to avoid rate-limit burst
_LIVE_FETCH_SEMAPHORE = asyncio.Semaphore(4)

_REPO_API_PREFIX = "/repos/"


class GitHubAPIError(Exception):
    """GitHub answered with an unexpected status.

    Raised instead of returning an empty result so that failures are visible
    in logs and job results, and so an error is never cached as "no data".
    """

    def __init__(self, status_code: int, message: str, url: str = ""):
        super().__init__(f"GitHub API {status_code} on {url}: {message}")
        self.status_code = status_code
        self.message = message
        self.url = url


class InvalidGitHubTokenError(Exception):
    """The OAuth access token presented at login was rejected by GitHub."""


def _raise_for_status(resp: httpx.Response, url: str) -> None:
    if resp.status_code == 200:
        return
    try:
        message = resp.json().get("message", "")
    except Exception:
        message = resp.text[:200]
    raise GitHubAPIError(resp.status_code, message, url)


def _with_is_issue(query: str) -> str:
    """GitHub's issue search rejects queries without is:issue / is:pull-request (HTTP 422)."""
    if "is:issue" in query or "is:pr" in query or "is:pull-request" in query:
        return query
    return f"{query} is:issue"


def repo_full_name_from_url(repository_url: str) -> str:
    """'https://api.github.com/repos/owner/name' -> 'owner/name' ('' if unparseable)."""
    if not repository_url or _REPO_API_PREFIX not in repository_url:
        return ""
    full_name = repository_url.split(_REPO_API_PREFIX, 1)[1].strip("/")
    return full_name if full_name.count("/") == 1 else ""


def repo_stub_from_issue(issue: Dict[str, Any], language: Optional[str] = None) -> Dict[str, Any]:
    """Minimal repository dict for a search-API issue.

    The issue search API returns ``repository_url`` but no ``repository`` object,
    so name, owner and URL are derived from that URL. Stars, forks and topics
    are not available without a further request.
    """
    repo = dict(issue.get("repository") or {})
    full_name = repo.get("full_name") or repo_full_name_from_url(issue.get("repository_url", ""))
    if full_name:
        repo.setdefault("full_name", full_name)
        repo.setdefault("name", full_name.split("/")[1])
        repo.setdefault("owner", {"login": full_name.split("/")[0]})
        repo.setdefault("html_url", f"https://github.com/{full_name}")
    if language and not repo.get("language"):
        repo["language"] = language
    return repo


def _get_client() -> httpx.AsyncClient:
    return _http.get()


async def close_client() -> None:
    await _http.close()


async def _gh_request(method: str, url: str, **kwargs) -> httpx.Response:
    """Make a GitHub API request with rate-limit awareness and connection reuse."""
    bucket = _bucket_for(url)
    remaining_before = _gh_rate_remaining.get(bucket)
    if remaining_before is not None and remaining_before < 2:
        logger.warning(
            "GitHub %s rate limit nearly exhausted (%d remaining). Throttling.",
            bucket,
            remaining_before,
        )
        await asyncio.sleep(1)

    client = _get_client()
    resp = await client.request(method, url, headers=HEADERS, **kwargs)

    remaining = resp.headers.get("X-RateLimit-Remaining")
    if remaining is not None:
        bucket = resp.headers.get("X-RateLimit-Resource", bucket)
        _gh_rate_remaining[bucket] = int(remaining)
        limit = resp.headers.get("X-RateLimit-Limit")
        if limit is not None:
            _gh_rate_limit[bucket] = int(limit)
        reset = resp.headers.get("X-RateLimit-Reset")
        if reset is not None:
            try:
                _gh_rate_reset[bucket] = float(reset)
            except ValueError:
                pass
        cap = _gh_rate_limit.get(bucket, 0)
        if cap and int(remaining) < cap * 0.1:
            logger.warning("GitHub %s rate limit low: %s of %d remaining", bucket, remaining, cap)

    if resp.status_code in (401, 403):
        logger.error(
            "GitHub API auth error: %d on %s. Check GITHUB_TOKEN validity.",
            resp.status_code,
            url,
        )

    return resp


# Cache key prefixes
_GITHUB_CACHE_PREFIX = "gh:"

# TTLs in seconds based on data freshness
TTL_USER = 3600  # GitHub profile rarely changes
TTL_USER_REPOS = 1800  # Repos change with pushes
TTL_REPO_LANGUAGES = 86400  # Language mix is very stable
TTL_REPO_ISSUES = 600  # Issues change frequently
TTL_SEARCH_GLOBAL = 600  # Search results are time-sensitive
TTL_SEARCH_TEXT = 600
TTL_TRENDING_REPOS = 1800  # Trending changes daily


def _cache_key(*parts: str) -> str:
    return f"{_GITHUB_CACHE_PREFIX}{':'.join(parts)}"


async def _cached_fetch(cache_key: str, ttl: int, fetcher) -> Any:
    """Fetch with stale-while-revalidate cache pattern and dedup."""
    return await cache_get_with_stale(cache_key, ttl, fetcher)


async def fetch_user(username: str) -> Optional[Dict[str, Any]]:
    """Fetch a GitHub user's public profile. Cached 1 hour."""
    key = _cache_key("user", username.lower())

    async def _fetch():
        url = f"{settings.GITHUB_API_BASE}/users/{username}"
        resp = await _gh_request("GET", url)
        if resp.status_code == 404:
            return None
        _raise_for_status(resp, url)
        return resp.json()

    return await _cached_fetch(key, TTL_USER, _fetch)


async def fetch_user_repos(username: str, per_page: int = 100) -> List[Dict[str, Any]]:
    """Fetch all public repos for a user. Cached 30 minutes."""
    key = _cache_key("repos", username.lower())

    async def _fetch():
        repos = []
        page = 1
        while True:
            resp = await _gh_request(
                "GET",
                f"{settings.GITHUB_API_BASE}/users/{username}/repos",
                params={
                    "per_page": per_page,
                    "page": page,
                    "sort": "updated",
                    "type": "owner",
                },
            )
            if resp.status_code == 404:
                break
            _raise_for_status(resp, f"/users/{username}/repos")
            data = resp.json()
            if not data:
                break
            repos.extend(data)
            if len(data) < per_page:
                break
            page += 1
        return repos

    return await _cached_fetch(key, TTL_USER_REPOS, _fetch)


async def fetch_repo_languages(full_name: str) -> Dict[str, int]:
    """Fetch language breakdown for a repo. Cached 24 hours."""
    key = _cache_key("lang", full_name.lower().replace("/", ":"))

    async def _fetch():
        resp = await _gh_request(
            "GET",
            f"{settings.GITHUB_API_BASE}/repos/{full_name}/languages",
        )
        if resp.status_code == 404:
            return {}
        _raise_for_status(resp, f"/repos/{full_name}/languages")
        return resp.json()

    return await _cached_fetch(key, TTL_REPO_LANGUAGES, _fetch)


async def fetch_issues_for_repo(
    full_name: str,
    labels: str = "good first issue,help wanted",
    state: str = "open",
    per_page: int = 30,
) -> List[Dict[str, Any]]:
    """Fetch issues from a specific repo. Cached 10 minutes."""
    key = _cache_key("issues", full_name.lower().replace("/", ":"), labels, state, str(per_page))

    async def _fetch():
        resp = await _gh_request(
            "GET",
            f"{settings.GITHUB_API_BASE}/repos/{full_name}/issues",
            params={
                "labels": labels,
                "state": state,
                "per_page": per_page,
                "sort": "updated",
            },
        )
        if resp.status_code == 404:
            return []
        _raise_for_status(resp, f"/repos/{full_name}/issues")
        return [i for i in resp.json() if "pull_request" not in i]

    return await _cached_fetch(key, TTL_REPO_ISSUES, _fetch)


async def search_issues_global(
    language: Optional[str] = None,
    label: str = "good first issue",
    per_page: int = 50,
    page: int = 1,
) -> Dict[str, Any]:
    """Search GitHub for good first issues globally. Cached 10 minutes."""
    key = _cache_key(
        "search-global",
        hashlib.md5(f"{language or ''}:{label}:{per_page}:{page}".encode()).hexdigest()[:12],
    )

    async def _fetch():
        query = f'label:"{label}" state:open is:issue'
        if language:
            query += f" {taxonomy.search_qualifier(language)}"

        resp = await _gh_request(
            "GET",
            f"{settings.GITHUB_API_BASE}/search/issues",
            params={
                "q": query,
                "sort": "updated",
                "order": "desc",
                "per_page": per_page,
                "page": page,
            },
        )
        _raise_for_status(resp, "/search/issues")
        return resp.json()

    return await _cached_fetch(key, TTL_SEARCH_GLOBAL, _fetch)


async def search_issues_free_text(
    query: str,
    language: Optional[str] = None,
    per_page: int = 30,
    page: int = 1,
) -> Dict[str, Any]:
    """Search GitHub issues by free text query. Cached 10 minutes."""
    key = _cache_key(
        "search-text",
        hashlib.md5(f"{query.lower()}:{language or ''}:{per_page}:{page}".encode()).hexdigest()[
            :12
        ],
    )

    async def _fetch():
        q = _with_is_issue(f"{query} state:open")
        if language:
            q += f" {taxonomy.search_qualifier(language)}"

        resp = await _gh_request(
            "GET",
            f"{settings.GITHUB_API_BASE}/search/issues",
            params={
                "q": q,
                "sort": "updated",
                "order": "desc",
                "per_page": per_page,
                "page": page,
            },
        )
        _raise_for_status(resp, "/search/issues")
        return resp.json()

    return await _cached_fetch(key, TTL_SEARCH_TEXT, _fetch)


async def search_trending_repos(
    language: Optional[str] = None,
    per_page: int = 30,
) -> List[Dict[str, Any]]:
    """Search for recently active, popular repos. Cached 30 minutes."""
    key = _cache_key("trending", language or "all", str(per_page))

    async def _fetch():
        since = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%d")
        query = f"stars:>100 pushed:>{since} fork:false"
        if language:
            query += f" {taxonomy.search_qualifier(language)}"

        resp = await _gh_request(
            "GET",
            f"{settings.GITHUB_API_BASE}/search/repositories",
            params={
                "q": query,
                "sort": "updated",
                "order": "desc",
                "per_page": per_page,
            },
        )
        _raise_for_status(resp, "/search/repositories")
        return resp.json().get("items", [])

    return await _cached_fetch(key, TTL_TRENDING_REPOS, _fetch)


async def fetch_live_issues_for_user(
    skill_json: dict,
    per_language_limit: int = 15,
    max_queries: int = 8,
    language: Optional[str] = None,
    labels: Optional[List[str]] = None,
) -> list[dict]:
    """
    Fetch live open issues from GitHub Search that match this user's skill
    fingerprint. Fires parallel queries (bounded by _LIVE_FETCH_SEMAPHORE)
    and returns a deduplicated flat list of raw GitHub issue dicts.

    ``language`` restricts every query to one language (the request's
    language filter). ``labels`` restricts which labels are searched; it
    defaults to both "good first issue" and "help wanted".

    Each returned dict is the raw GitHub Search API issue object with an
    extra key ``_repo``: a repository dict derived from ``repository_url``
    (the search API does not embed one), with ``language`` set to the
    language the query searched for.
    """
    if not skill_json:
        return []

    search_labels = labels or ["good first issue", "help wanted"]

    if language:
        langs = [language.lower()]
    else:
        langs = [
            lang
            for lang, _ in sorted(
                skill_json.get("languages", {}).items(),
                key=lambda kv: kv[1],
                reverse=True,
            )[:3]
        ]

    # (query, language the query is restricted to)
    queries: list[tuple[str, Optional[str]]] = []
    for lang in langs:
        qualifier = taxonomy.search_qualifier(lang)
        for label in search_labels:
            queries.append((f'label:"{label}" {qualifier} state:open is:issue', lang))

    # Topic queries can't be language-checked, so skip them when filtering by language.
    if not language and "good first issue" in search_labels:
        for topic in skill_json.get("topics", [])[:2]:
            queries.append((f'topic:{topic} label:"good first issue" state:open is:issue', None))

    queries = queries[:max_queries]

    # Rate-limit budget: skip rather than burn the search bucket (30/min
    # authenticated) when it can't cover this request's queries.
    search_left = rate_remaining("search")
    if search_left is not None and search_left < len(queries):
        logger.warning(
            "GitHub search budget too low (%d left, %d queries needed) — skipping live fetch",
            search_left,
            len(queries),
        )
        return []

    async def _run_query(q: str, lang: Optional[str]) -> list[dict]:
        async with _LIVE_FETCH_SEMAPHORE:
            try:
                raw = await search_issues_free_text(q, per_page=per_language_limit)
            except Exception as exc:
                logger.warning("Live GitHub query failed (%s): %s", q, exc)
                return []
            enriched = []
            for issue in raw.get("items", []):
                if issue.get("pull_request"):
                    continue
                issue = dict(issue)
                display = (taxonomy.github_language(lang) or lang) if lang else None
                issue["_repo"] = repo_stub_from_issue(issue, language=display)
                enriched.append(issue)
            return enriched

    all_results = await asyncio.gather(*[_run_query(q, lang) for q, lang in queries])

    # Flatten and deduplicate by GitHub issue ID
    seen_ids: set[int] = set()
    deduped: list[dict] = []
    for batch in all_results:
        for issue in batch:
            issue_id = issue.get("id")
            if issue_id and issue_id not in seen_ids:
                seen_ids.add(issue_id)
                deduped.append(issue)

    return deduped


async def verify_oauth_token(access_token: str) -> Dict[str, Any]:
    """Return the GitHub profile that owns ``access_token``.

    This is the login proof: identity comes from GitHub's answer, never from
    the client. Uses the user's token, not the server's GITHUB_TOKEN, and is
    never cached.

    Raises InvalidGitHubTokenError if GitHub rejects the token, GitHubAPIError on
    any other unexpected response.
    """
    url = f"{settings.GITHUB_API_BASE}/user"
    client = _get_client()
    resp = await client.get(
        url,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    if resp.status_code in (401, 403):
        raise InvalidGitHubTokenError("GitHub rejected the access token")
    _raise_for_status(resp, url)
    profile = resp.json()
    if not isinstance(profile, dict) or "id" not in profile or "login" not in profile:
        raise GitHubAPIError(resp.status_code, "unexpected /user payload", url)
    return profile


# ── Batched metadata (GraphQL first, REST fallback) ───────────────────────

GRAPHQL_BATCH = 40
TTL_REPO_META = 6 * 3600
_REST_FALLBACK_CONCURRENCY = asyncio.Semaphore(5)

_REPO_FIELDS = """
  databaseId nameWithOwner description url stargazerCount forkCount isArchived
  pushedAt primaryLanguage { name } repositoryTopics(first: 10) { nodes { topic { name } } }
"""


def _split_full_name(full_name: str) -> tuple[str, str]:
    owner, name = full_name.split("/", 1)
    return owner, name


def _gql_str(value: str) -> str:
    """GraphQL string literal (json.dumps escapes quotes and backslashes)."""
    import json

    return json.dumps(value)


async def _graphql(query: str) -> Dict[str, Any]:
    """POST a GraphQL query; returns ``data`` (partial data is fine)."""
    url = settings.GITHUB_GRAPHQL_URL
    resp = await _gh_request("POST", url, json={"query": query})
    _raise_for_status(resp, url)
    payload = resp.json()
    if payload.get("data") is None:
        message = "; ".join(e.get("message", "") for e in payload.get("errors") or [])
        raise GitHubAPIError(resp.status_code, message or "no data", url)
    return payload["data"]


def _repo_meta_from_graphql(node: Dict[str, Any]) -> Dict[str, Any]:
    full_name = node["nameWithOwner"]
    return {
        "github_id": node["databaseId"],
        "full_name": full_name,
        "name": full_name.split("/", 1)[1],
        "owner_login": full_name.split("/", 1)[0],
        "description": node.get("description"),
        "html_url": node.get("url") or f"https://github.com/{full_name}",
        "stars": node.get("stargazerCount") or 0,
        "forks": node.get("forkCount") or 0,
        "is_archived": bool(node.get("isArchived")),
        "pushed_at": node.get("pushedAt"),
        "primary_language": (node.get("primaryLanguage") or {}).get("name"),
        "topics": [
            n["topic"]["name"] for n in (node.get("repositoryTopics") or {}).get("nodes", [])
        ],
    }


def _repo_meta_from_rest(data: Dict[str, Any]) -> Dict[str, Any]:
    full_name = data["full_name"]
    return {
        "github_id": data["id"],
        "full_name": full_name,
        "name": data.get("name") or full_name.split("/", 1)[1],
        "owner_login": (data.get("owner") or {}).get("login") or full_name.split("/", 1)[0],
        "description": data.get("description"),
        "html_url": data.get("html_url") or f"https://github.com/{full_name}",
        "stars": data.get("stargazers_count") or 0,
        "forks": data.get("forks_count") or 0,
        "is_archived": bool(data.get("archived")),
        "pushed_at": data.get("pushed_at"),
        "primary_language": data.get("language"),
        "topics": data.get("topics") or [],
    }


async def fetch_repository_rest(full_name: str) -> Optional[Dict[str, Any]]:
    """One repository's metadata via REST (cached 6h); None if it doesn't exist."""
    key = _cache_key("repo-meta", full_name.lower().replace("/", ":"))

    async def _fetch():
        url = f"{settings.GITHUB_API_BASE}/repos/{full_name}"
        resp = await _gh_request("GET", url)
        if resp.status_code in (404, 451):
            return None
        _raise_for_status(resp, url)
        return _repo_meta_from_rest(resp.json())

    return await _cached_fetch(key, TTL_REPO_META, _fetch)


async def fetch_repositories(full_names: List[str]) -> Dict[str, Dict[str, Any]]:
    """Metadata for many repositories, keyed by the requested full name.

    Search results don't include repository data, so this fills in the real
    GitHub id, stars, forks, topics, language and last push. One GraphQL
    request per 40 repositories; falls back to (cached) REST per repository
    if GraphQL is unavailable. Repositories that can't be fetched are missing
    from the result.
    """
    names = [n for n in dict.fromkeys(full_names) if n and n.count("/") == 1]
    result: Dict[str, Dict[str, Any]] = {}
    failed: List[str] = []

    for start in range(0, len(names), GRAPHQL_BATCH):
        chunk = names[start : start + GRAPHQL_BATCH]
        parts = []
        for i, full_name in enumerate(chunk):
            owner, name = _split_full_name(full_name)
            parts.append(
                f"r{i}: repository(owner: {_gql_str(owner)}, name: {_gql_str(name)}) {{{_REPO_FIELDS}}}"
            )
        try:
            data = await _graphql("query {\n" + "\n".join(parts) + "\n}")
        except Exception as exc:
            logger.warning("GraphQL repository batch failed (%s); using REST", exc)
            failed.extend(chunk)
            continue
        for i, full_name in enumerate(chunk):
            node = data.get(f"r{i}")
            if node:
                result[full_name] = _repo_meta_from_graphql(node)

    async def _rest(full_name: str):
        async with _REST_FALLBACK_CONCURRENCY:
            try:
                meta = await fetch_repository_rest(full_name)
            except Exception as exc:
                logger.warning("Repository metadata for %s unavailable: %s", full_name, exc)
                return
            if meta:
                result[full_name] = meta

    await asyncio.gather(*[_rest(n) for n in failed])
    return result


def _issue_state_from_rest(data: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "state": data.get("state", "open"),
        "comments": data.get("comments", 0),
        "updated_at": data.get("updated_at"),
        "labels": [lb["name"] for lb in data.get("labels", []) if isinstance(lb, dict)],
    }


async def fetch_issue_states(
    refs: List[tuple[str, int]],
) -> Dict[tuple[str, int], Optional[Dict[str, Any]]]:
    """Current state of many issues: {(full_name, number): {...} or None}.

    None means the issue (or its repository) no longer exists or is not
    accessible — treat it as closed. Refs whose lookup failed for another
    reason are absent, so the caller can retry them later.
    """
    by_repo: Dict[str, List[int]] = {}
    for full_name, number in refs:
        if full_name and full_name.count("/") == 1:
            by_repo.setdefault(full_name, []).append(number)

    result: Dict[tuple[str, int], Optional[Dict[str, Any]]] = {}
    failed: List[tuple[str, int]] = []
    repos = list(by_repo.items())

    # Up to GRAPHQL_BATCH issues per request, grouped by repository.
    batch: List[tuple[str, List[int]]] = []
    batch_size = 0
    batches: List[List[tuple[str, List[int]]]] = []
    for full_name, numbers in repos:
        for k in range(0, len(numbers), GRAPHQL_BATCH):
            part = numbers[k : k + GRAPHQL_BATCH]
            if batch_size + len(part) > GRAPHQL_BATCH and batch:
                batches.append(batch)
                batch, batch_size = [], 0
            batch.append((full_name, part))
            batch_size += len(part)
    if batch:
        batches.append(batch)

    for group in batches:
        parts = []
        for ri, (full_name, numbers) in enumerate(group):
            owner, name = _split_full_name(full_name)
            fields = " ".join(
                f"i{n}: issue(number: {int(n)}) {{ state updatedAt comments {{ totalCount }} "
                f"labels(first: 20) {{ nodes {{ name }} }} }}"
                for n in numbers
            )
            parts.append(
                f"r{ri}: repository(owner: {_gql_str(owner)}, name: {_gql_str(name)}) {{ {fields} }}"
            )
        try:
            data = await _graphql("query {\n" + "\n".join(parts) + "\n}")
        except Exception as exc:
            logger.warning("GraphQL issue batch failed (%s); using REST", exc)
            failed.extend((fn, n) for fn, nums in group for n in nums)
            continue
        for ri, (full_name, numbers) in enumerate(group):
            repo_node = data.get(f"r{ri}")
            for n in numbers:
                node = (repo_node or {}).get(f"i{n}")
                if node is None:
                    result[(full_name, n)] = None
                    continue
                result[(full_name, n)] = {
                    "state": node["state"].lower(),
                    "comments": (node.get("comments") or {}).get("totalCount", 0),
                    "updated_at": node.get("updatedAt"),
                    "labels": [lb["name"] for lb in (node.get("labels") or {}).get("nodes", [])],
                }

    async def _rest(ref: tuple[str, int]):
        full_name, number = ref
        async with _REST_FALLBACK_CONCURRENCY:
            url = f"{settings.GITHUB_API_BASE}/repos/{full_name}/issues/{number}"
            try:
                resp = await _gh_request("GET", url)
                if resp.status_code in (404, 410):
                    result[ref] = None
                    return
                _raise_for_status(resp, url)
                result[ref] = _issue_state_from_rest(resp.json())
            except Exception as exc:
                logger.warning("Issue %s#%s state unavailable: %s", full_name, number, exc)

    await asyncio.gather(*[_rest(r) for r in failed])
    return result

"""Regression tests for the automated review findings on PR #5."""

import time
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import jwt
from app.core import security
from app.services import github_service, matching_service, search_service, skill_service


def test_zero_expiry_is_honoured():
    token = security.create_access_token({"sub": "1", "sid": "s"}, expires_delta=timedelta(0))
    claims = jwt.decode(token, options={"verify_signature": False})
    assert claims["exp"] == claims["iat"]


def test_unix_socket_redis_url_is_shared_storage():
    from app.core import ratelimit

    with patch.object(ratelimit.settings, "REDIS_URL", "unix:///run/redis.sock"):
        assert ratelimit._storage_uri() == "redis+unix:///run/redis.sock"


def test_exhausted_search_budget_recovers_after_reset(monkeypatch):
    monkeypatch.setattr(github_service, "_gh_rate_remaining", {"search": 0})
    monkeypatch.setattr(github_service, "_gh_rate_reset", {"search": time.time() - 1})
    assert github_service.rate_remaining("search") is None  # window over: unknown again


def test_search_budget_still_respected_before_reset(monkeypatch):
    monkeypatch.setattr(github_service, "_gh_rate_remaining", {"search": 0})
    monkeypatch.setattr(github_service, "_gh_rate_reset", {"search": time.time() + 60})
    assert github_service.rate_remaining("search") == 0


def test_live_language_filter_accepts_aliases():
    match = {"issue": {}, "repository": {"primary_language": "C++"}}
    assert matching_service._live_match_passes_filters(match, {"language": "cpp"})
    assert not matching_service._live_match_passes_filters(match, {"language": "rust"})


async def test_hyphenated_good_first_issue_detected():
    intent = await search_service.parse_natural_query("python good-first-issue parser")
    assert "good_first" in intent.labels
    assert intent.difficulty == "beginner"


def test_intermediate_difficulty_filters_complexity():
    intent = search_service.SearchIntent(difficulty="intermediate")
    sql = " ".join(str(c) for c in search_service._filter_conditions(intent))
    assert "complexity_score BETWEEN" in sql


async def test_unrecognised_hash_query_has_no_vector():
    with patch.object(skill_service.ai_service, "EMBEDDINGS_ENABLED", False):
        assert await skill_service.query_to_vector("make it faster please") == (None, None)


async def test_github_fallback_does_not_duplicate_database_results():
    issue = MagicMock(github_id=42)
    db_hit = {
        "issue": issue,
        "repository": MagicMock(),
        "match_score": 0.9,
        "matching_skills": [],
        "why_matched": "",
    }
    dup = {
        "issue": MagicMock(github_id=42),
        "repository": MagicMock(),
        "match_score": 0.3,
        "matching_skills": [],
        "why_matched": "",
    }
    new = {
        "issue": MagicMock(github_id=43),
        "repository": MagicMock(),
        "match_score": 0.3,
        "matching_skills": [],
        "why_matched": "",
    }
    with (
        patch.object(search_service, "_db_search", new=AsyncMock(return_value=[db_hit])),
        patch.object(search_service, "_github_fallback", new=AsyncMock(return_value=[dup, new])),
    ):
        results, _ = await search_service.smart_search(MagicMock(), "parser bug", None)
    assert sorted(r["issue"].github_id for r in results) == [42, 43]

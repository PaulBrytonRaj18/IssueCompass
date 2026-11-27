"""Edge-case and boundary-value tests for all backend services."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.models.models import Issue, Repository
from app.services import matching_service, scoring_service
from app.services.search_service import (
    _keyword_relevance_score,
    expand_query,
    parse_natural_query,
)
from app.services.skill_service import (
    build_skill_fingerprint,
    extract_required_skills,
    issue_text_to_vector,
    skill_fingerprint_to_vector,
)

# ═══════════════════════════════════════════════════════════════════════════
# scoring_service edge cases
# ═══════════════════════════════════════════════════════════════════════════


def _make_repo(**kwargs):
    defaults = dict(
        id=1,
        github_id=1,
        full_name="owner/repo",
        name="repo",
        owner_login="owner",
        html_url="https://github.com/owner/repo",
        stars=100,
        forks=10,
        primary_language="python",
        topics=[],
        is_archived=False,
        last_indexed=datetime.now(timezone.utc),
    )
    defaults.update(kwargs)
    return MagicMock(spec=Repository, **defaults)


def _make_issue(**kwargs):
    defaults = dict(
        id=1,
        github_id=100,
        number=1,
        title="Test issue",
        body="Fix the bug",
        html_url="https://github.com/owner/repo/issues/1",
        state="open",
        labels=[],
        is_good_first_issue=False,
        is_help_wanted=False,
        comments=5,
        created_at=datetime.now(timezone.utc),
        required_skills={"categories": {"backend": ["python"]}, "labels": []},
    )
    defaults.update(kwargs)
    return MagicMock(spec=Issue, **defaults)


class TestScoringEdgeCases:
    """Boundary cases for the single scoring pass."""

    def test_score_issue_with_mock_rows(self):
        repo = _make_repo(pushed_at=datetime.now(timezone.utc))
        issue = _make_issue(
            updated_at=None, skill_vector=None, embedding_model=None, complexity_score=0.5
        )
        result = scoring_service.score_issue({"languages": {"python": 1.0}}, issue, repo)
        assert 0.0 <= result.total <= 1.0

    def test_malformed_dates_are_unknown(self):
        assert scoring_service.freshness_factor({"updated_at": "not-a-date"}) is None

    def test_explanation_without_skills(self):
        result = scoring_service.score_issue({}, {"title": "x", "labels": []}, {})
        assert result.explanation.startswith("Partial match")


# ═══════════════════════════════════════════════════════════════════════════
# matching_service edge cases
# ═══════════════════════════════════════════════════════════════════════════


class TestMatchingEdgeCases:
    def test_cosine_similarity_identical_large_vectors(self):
        a = [0.5] * 128
        assert matching_service.cosine_similarity(a, a) == pytest.approx(1.0, rel=1e-6)

    def test_cosine_similarity_zero_vector_input(self):
        """Zero vector should not crash (div by zero protection)."""
        assert matching_service.cosine_similarity([0.0, 0.0], [1.0, 0.0]) == 0.0

    def test_cosine_similarity_both_zero(self):
        assert matching_service.cosine_similarity([0.0, 0.0], [0.0, 0.0]) == 0.0

    def test_cosine_similarity_negative_values(self):
        sim = matching_service.cosine_similarity([-1.0, 0.0], [1.0, 0.0])
        assert sim == -1.0

    def test_fingerprint_cache_key_deterministic(self):
        skills = {"languages": {"python": 0.5}, "topics": ["web"]}
        k1 = matching_service._fingerprint_cache_key(skills)
        k2 = matching_service._fingerprint_cache_key(skills)
        assert k1 == k2

    def test_fingerprint_cache_key_handles_deeply_nested(self):
        skills = {"a": {"b": {"c": [1, 2, 3]}}, "d": {"e": None}}
        key = matching_service._fingerprint_cache_key(skills)
        assert isinstance(key, str)
        assert len(key) > 0

    def test_convert_raw_issue_no_labels(self):
        d = matching_service._convert_raw_issue_to_match_dict(
            {
                "id": 1,
                "number": 1,
                "title": "x",
                "body": "",
                "html_url": "",
                "labels": [],
                "comments": 0,
                "created_at": "2025-01-01T00:00:00Z",
                "updated_at": None,
                "pull_request": None,
            },
            {
                "full_name": "a/b",
                "name": "b",
                "html_url": "",
                "language": "Go",
                "stargazers_count": 0,
                "forks_count": 0,
                "topics": [],
                "archived": False,
            },
        )
        assert d["issue"]["is_good_first_issue"] is False
        assert d["repository"]["primary_language"] == "Go"


# ═══════════════════════════════════════════════════════════════════════════
# search_service edge cases
# ═══════════════════════════════════════════════════════════════════════════


class TestSearchEdgeCases:
    async def test_parse_query_unicode(self):
        intent = await parse_natural_query("поиск python бэкенд")
        assert intent is not None
        assert "python" in intent.languages

    async def test_parse_query_special_chars(self):
        intent = await parse_natural_query("!@#$%^&*() python backend issues")
        assert "python" in intent.languages

    async def test_parse_query_with_emoji(self):
        intent = await parse_natural_query("🐍 python bug fix")
        assert intent.keywords

    async def test_parse_query_very_long(self):
        long = "python " * 500
        intent = await parse_natural_query(long)
        assert intent is not None

    async def test_parse_query_only_stop_words(self):
        intent = await parse_natural_query("the a an in of to is")
        assert len(intent.keywords) <= 3

    async def test_keyword_relevance_score_no_keywords(self):
        intent = MagicMock()
        intent.keywords = []
        intent.languages = []
        intent.difficulty = None
        intent.labels = []
        intent.categories = []
        score = _keyword_relevance_score(
            MagicMock(title="test", body="test body", labels=[]),
            intent,
        )
        assert score == 0.3  # base score when no keywords match

    async def test_expand_query_empty_intent(self):
        intent = MagicMock(keywords=[], languages=[], difficulty=None, labels=[], categories=[])
        result = expand_query(intent)
        assert result == ""


# ═══════════════════════════════════════════════════════════════════════════
# skill_service edge cases
# ═══════════════════════════════════════════════════════════════════════════


class TestSkillEdgeCases:
    async def test_build_skill_fingerprint_empty(self):
        fp = await build_skill_fingerprint([])
        assert fp["total_repos"] == 0
        assert fp["languages"] == {}

    async def test_build_skill_fingerprint_all_forks(self):
        repos = [
            {"name": "f1", "language": "Python", "fork": True},
            {"name": "f2", "language": "Java", "fork": True},
        ]
        fp = await build_skill_fingerprint(repos)
        assert fp["total_repos"] == 0

    async def test_build_skill_fingerprint_no_language(self):
        repos = [
            {"name": "unknown", "language": None, "fork": False},
        ]
        fp = await build_skill_fingerprint(repos)
        assert fp["total_repos"] == 1

    async def test_skill_fingerprint_to_vector_empty_profile(self):
        fp = {
            "languages": {},
            "topics": [],
            "categories": {},
            "experience_level": "beginner",
            "top_skills": [],
            "total_repos": 0,
            "total_stars_received": 0,
        }
        vec, model = await skill_fingerprint_to_vector(fp)
        assert len(vec) == 128
        assert model == "hash-v2"

    async def test_issue_text_to_vector_empty_input(self):
        vec, _ = await issue_text_to_vector("", "", [])
        assert len(vec) == 128

    async def test_issue_text_to_vector_none_input(self):
        vec, _ = await issue_text_to_vector(None, None, None)
        assert len(vec) == 128

    async def test_extract_required_skills_minimal(self):
        skills = await extract_required_skills("Fix", "Simple fix", [])
        assert "categories" in skills
        assert "complexity" in skills

    async def test_extract_required_skills_no_labels(self):
        skills = await extract_required_skills("Add feature", "Implement the feature", None)
        assert skills["complexity"] == 0.35  # 5 words → < 30 threshold


# ═══════════════════════════════════════════════════════════════════════════
# ai_service edge cases
# ═══════════════════════════════════════════════════════════════════════════


class TestAIEdgeCases:
    async def test_parse_query_groq_retry_then_fail(self):
        """When Groq fails repeatedly, should return None (not crash)."""
        with (
            patch("app.services.ai_service.AI_ENABLED", True),
            patch("app.services.ai_service.cache_get", new=AsyncMock(return_value=None)),
            patch("app.services.ai_service.cache_set", new=AsyncMock()),
            patch("app.services.ai_service._call_groq", new=AsyncMock(return_value=None)),
        ):
            from app.services.ai_service import parse_query_with_ai

            result = await parse_query_with_ai("test query")
            assert result is None

    async def test_parse_query_empty_cache_miss_fallback(self):
        """With AI disabled, should return None immediately."""
        with patch("app.services.ai_service.AI_ENABLED", False):
            from app.services.ai_service import parse_query_with_ai

            result = await parse_query_with_ai("test")
            assert result is None


# ═══════════════════════════════════════════════════════════════════════════
# github_service edge cases
# ═══════════════════════════════════════════════════════════════════════════


class TestGithubEdgeCases:
    async def test_fetch_user_returned_none(self):
        """A 404 response should propagate as None."""
        from app.services.github_service import fetch_user

        mock_resp = MagicMock(status_code=404, headers={})
        with patch(
            "app.services.github_service._gh_request", new=AsyncMock(return_value=mock_resp)
        ):
            result = await fetch_user("nobody")
            assert result is None

    async def test_search_issues_global_empty_response(self):
        """Empty search should still return a dict, not crash."""
        from app.services.github_service import search_issues_global

        mock_resp = MagicMock(status_code=200, headers={"X-RateLimit-Remaining": "100"})
        mock_resp.json = MagicMock(return_value={"items": [], "total_count": 0})
        with patch(
            "app.services.github_service._gh_request", new=AsyncMock(return_value=mock_resp)
        ):
            result = await search_issues_global()
            assert isinstance(result, dict)
            assert result["items"] == []


# ═══════════════════════════════════════════════════════════════════════════
# worker edge cases
# ═══════════════════════════════════════════════════════════════════════════


class TestWorkerEdgeCases:
    async def test_full_index_no_languages(self):
        """Should handle empty language list gracefully."""
        from app.worker import full_index

        with patch("app.core.cache.cache_delete_pattern", new=AsyncMock()):
            result = await full_index({}, languages=[])
            assert result["total_indexed"] == 0

    async def test_cleanup_stale_zero_rows(self):
        """Should not crash when no stale issues exist."""
        from app.worker import cleanup_stale_issues_task

        mock_db = AsyncMock()
        mock_result = MagicMock()
        mock_result.fetchall.return_value = []
        mock_db.execute = AsyncMock(return_value=mock_result)
        mock_db.commit = AsyncMock()

        mock_session_local = MagicMock()
        mock_session_local.return_value.__aenter__.return_value = mock_db

        with patch("app.worker.AsyncSessionLocal", mock_session_local):
            await cleanup_stale_issues_task({})
            assert mock_db.execute.called
            assert mock_db.commit.called

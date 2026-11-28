"""Tests for the single scoring pass (app.services.scoring_service)."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from app.services import scoring_service as s

NOW = datetime.now(timezone.utc)

PY_USER = {
    "languages": {"python": 0.8, "javascript": 0.2},
    "topics": ["fastapi"],
    "top_skills": ["python", "fastapi", "postgresql"],
    "experience_level": "beginner",
}


def _issue(**kw):
    base = {
        "id": 1,
        "title": "Add pagination to the FastAPI users endpoint",
        "body": "Uses PostgreSQL",
        "labels": ["good first issue"],
        "is_good_first_issue": True,
        "required_skills": {"skills": ["fastapi", "postgresql"], "complexity": 0.25},
        "updated_at": NOW - timedelta(days=2),
        "skill_vector": None,
        "embedding_model": None,
    }
    base.update(kw)
    return base


def _repo(**kw):
    base = {
        "primary_language": "Python",
        "stars": 5000,
        "forks": 400,
        "pushed_at": NOW - timedelta(days=1),
        "is_archived": False,
    }
    base.update(kw)
    return base


class TestFactors:
    def test_semantic_requires_same_model(self):
        v = [1.0, 0.0]
        assert s.semantic_factor(v, "jina:128", v, "jina:128") == pytest.approx(1.0)
        assert s.semantic_factor(v, "jina:128", v, "hash-v2") is None
        assert s.semantic_factor(None, "jina:128", v, "jina:128") is None

    def test_skill_overlap_coverage_and_language(self):
        overlap, matched = s.skill_overlap_factor(
            {"python", "fastapi"}, {"fastapi", "redis"}, "Python"
        )
        assert overlap == pytest.approx(0.6 * 0.5 + 0.4 * 1.0)
        assert matched[0] == "python" and "fastapi" in matched

    def test_skill_overlap_unknown_when_no_data(self):
        assert s.skill_overlap_factor({"python"}, set(), None) == (None, [])

    def test_difficulty_fit_prefers_matching_level(self):
        assert s.difficulty_fit_factor("beginner", 0.25) == 1.0
        assert s.difficulty_fit_factor("beginner", 0.8) < s.difficulty_fit_factor("advanced", 0.8)
        assert s.difficulty_fit_factor("beginner", None) is None

    def test_repo_activity_from_last_push(self):
        assert s.repo_activity_factor(_repo(pushed_at=NOW - timedelta(days=2))) == 1.0
        assert s.repo_activity_factor(_repo(pushed_at=NOW - timedelta(days=400))) == 0.1
        assert s.repo_activity_factor(_repo(is_archived=True)) == 0.0
        assert s.repo_activity_factor(_repo(pushed_at=None)) is None

    def test_popularity_log_scaled_and_unknown(self):
        small = s.popularity_factor(_repo(stars=10, forks=1))
        big = s.popularity_factor(_repo(stars=50_000, forks=5_000))
        assert 0 < small < big <= 1.0
        # Search results have no star count: unknown, not zero.
        assert s.popularity_factor({"stars": None, "pushed_at": None}) is None

    def test_freshness(self):
        assert s.freshness_factor({"updated_at": NOW}) == 1.0
        assert s.freshness_factor({"updated_at": (NOW - timedelta(days=365)).isoformat()}) == 0.15
        assert s.freshness_factor({"updated_at": None, "created_at": None}) is None

    def test_naive_datetimes_accepted(self):
        naive = datetime.now() - timedelta(days=1)
        assert s.freshness_factor({"updated_at": naive}) == 1.0
        assert s.repo_activity_factor({"pushed_at": naive}) == 1.0


class TestCombine:
    def test_all_factors_present_is_weighted_mean(self):
        factors = {k: 1.0 for k in s.FACTORS}
        assert s.combine(factors) == 1.0

    def test_missing_factors_are_rescaled_not_zeroed(self):
        """A live result without a vector must not be treated as 0 similarity."""
        with_all = {k: 0.8 for k in s.FACTORS}
        without_semantic = dict(with_all, semantic=None)
        as_zero = dict(with_all, semantic=0.0)
        assert s.combine(without_semantic) > s.combine(as_zero)
        assert s.combine(without_semantic) < s.combine(with_all)  # small penalty only

    def test_nothing_known_scores_zero(self):
        assert s.combine({k: None for k in s.FACTORS}) == 0.0

    def test_weights_come_from_settings(self):
        from app.core.config import get_settings

        factors = {k: 0.0 for k in s.FACTORS}
        factors["freshness"] = 1.0
        base = s.combine(factors)
        with patch.object(get_settings(), "SCORE_WEIGHT_FRESHNESS", 10.0):
            assert s.combine(factors) > base

    def test_result_is_clamped(self):
        assert 0.0 <= s.combine({k: 1.0 for k in s.FACTORS}) <= 1.0


class TestScoreIssue:
    def test_good_fit_scores_high_with_explanation(self):
        result = s.score_issue(PY_USER, _issue(), _repo())
        assert result.total >= s.QUALITY_GOOD
        assert "python" in result.matched_skills
        assert "match" in result.explanation.lower()
        assert "5,000 stars" in result.explanation

    def test_wrong_stack_scores_lower(self):
        rust_issue = _issue(
            title="Fix borrow checker error in parser",
            body="",
            required_skills={"skills": ["rust"], "complexity": 0.8},
            labels=[],
            is_good_first_issue=False,
        )
        good = s.score_issue(PY_USER, _issue(), _repo()).total
        bad = s.score_issue(PY_USER, rust_issue, _repo(primary_language="Rust")).total
        assert bad < good

    def test_live_dict_without_metadata_still_ranks_reasonably(self):
        live_issue = {
            "id": None,
            "title": "FastAPI docs: document dependency overrides",
            "body": "",
            "labels": ["good first issue"],
            "is_good_first_issue": True,
            "required_skills": {},
            "updated_at": NOW.isoformat(),
        }
        live_repo = {"primary_language": "python", "stars": None, "forks": None, "pushed_at": None}
        result = s.score_issue(PY_USER, live_issue, live_repo)
        assert result.factors["semantic"] is None
        assert result.factors["popularity"] is None
        assert result.total > 0.5
        assert "fastapi" in result.matched_skills

    def test_empty_user_does_not_crash(self):
        result = s.score_issue({}, _issue(), _repo())
        assert 0.0 <= result.total <= 1.0

    def test_orm_like_objects_accepted(self):
        from app.models.models import Issue, Repository

        issue = Issue(id=1, title="python bug", labels=[], required_skills={}, updated_at=NOW)
        repo = Repository(
            primary_language="Python", stars=10, forks=0, pushed_at=NOW, is_archived=False
        )
        assert s.score_issue(PY_USER, issue, repo).total > 0


def test_zero_vector_is_unknown_not_dissimilar():
    """Found by the offline evaluation: issues with no recognised skills got 0 similarity."""
    zero, unit = [0.0, 0.0], [1.0, 0.0]
    assert s.semantic_factor(unit, "m", zero, "m") is None

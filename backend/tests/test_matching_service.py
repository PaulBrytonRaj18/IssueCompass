from app.services import matching_service


def test_cosine_similarity_identical():
    a = [1.0, 0.0, 0.0]
    b = [1.0, 0.0, 0.0]
    assert matching_service.cosine_similarity(a, b) == 1.0


def test_cosine_similarity_orthogonal():
    a = [1.0, 0.0]
    b = [0.0, 1.0]
    assert matching_service.cosine_similarity(a, b) == 0.0


def test_cosine_similarity_zero_vector():
    a = [0.0, 0.0]
    b = [1.0, 0.0]
    assert matching_service.cosine_similarity(a, b) == 0.0


def test_cosine_similarity_partial():
    a = [1.0, 1.0]
    b = [1.0, 0.0]
    result = matching_service.cosine_similarity(a, b)
    assert 0.5 < result < 1.0


class TestFingerprintCacheKey:
    """Tests for the Redis cache key generator."""

    def test_key_is_order_independent(self):
        a = matching_service._fingerprint_cache_key(
            {"languages": {"python": 0.6, "typescript": 0.4}}
        )
        b = matching_service._fingerprint_cache_key(
            {"languages": {"typescript": 0.4, "python": 0.6}}
        )
        assert a == b

    def test_key_starts_with_prefix(self):
        key = matching_service._fingerprint_cache_key({"languages": {"rust": 1.0}})
        assert key.startswith("live_matches:")

    def test_different_skills_produce_different_keys(self):
        key_a = matching_service._fingerprint_cache_key({"languages": {"python": 1.0}})
        key_b = matching_service._fingerprint_cache_key({"languages": {"rust": 1.0}})
        assert key_a != key_b

    def test_empty_skill_json_does_not_crash(self):
        key = matching_service._fingerprint_cache_key({})
        assert isinstance(key, str) and len(key) > 0


class TestConvertRawIssueToMatchDict:
    """Tests for the live-issue shape converter."""

    RAW_ISSUE = {
        "id": 123456789,
        "number": 42,
        "title": "Fix null pointer in parser",
        "body": "Steps to reproduce...",
        "html_url": "https://github.com/org/repo/issues/42",
        "labels": [{"name": "good first issue"}],
        "comments": 5,
        "created_at": "2025-04-01T00:00:00Z",
        "updated_at": "2025-05-01T00:00:00Z",
        "pull_request": None,
    }
    RAW_REPO = {
        "full_name": "org/repo",
        "name": "repo",
        "html_url": "https://github.com/org/repo",
        "language": "Go",
        "stargazers_count": 2000,
        "forks_count": 150,
        "topics": ["cli", "tooling"],
        "archived": False,
    }
    USER_SKILLS = {
        "languages": {"go": 0.9},
        "topics": ["cli"],
        "top_skills": ["golang"],
    }

    def test_produces_required_keys(self):
        d = matching_service._convert_raw_issue_to_match_dict(self.RAW_ISSUE, self.RAW_REPO)
        required = ["_is_live", "_raw", "is_live_result", "issue", "repository"]
        for key in required:
            assert key in d, f"Missing key: {key}"

    def test_is_live_flag_is_true(self):
        d = matching_service._convert_raw_issue_to_match_dict(self.RAW_ISSUE, self.RAW_REPO)
        assert d["_is_live"] is True
        assert d["is_live_result"] is True

    def test_good_first_issue_flag_set(self):
        d = matching_service._convert_raw_issue_to_match_dict(self.RAW_ISSUE, self.RAW_REPO)
        assert d["issue"]["is_good_first_issue"] is True

    def test_scored_live_match_contains_overlap(self):
        from unittest.mock import MagicMock

        d = matching_service._convert_raw_issue_to_match_dict(self.RAW_ISSUE, self.RAW_REPO)
        user = MagicMock(skill_json=self.USER_SKILLS, skill_vector=None, embedding_model=None)
        matching_service._score_live(d, user)
        assert "go" in d["matching_skills"]
        assert 0 < d["match_score"] <= 1
        assert d["why_matched"].endswith("(live from GitHub)")


class TestFindMatchingSkills:
    def test_returns_matching_skills(self):
        user_skills = {
            "languages": {"python": 0.8, "javascript": 0.2},
            "topics": ["api", "web"],
            "top_skills": ["fastapi"],
        }
        issue_skills = {
            "categories": {"backend": ["python", "fastapi"], "frontend": ["react"]},
        }
        result = matching_service.find_matching_skills(user_skills, issue_skills)
        assert "python" in result
        assert "fastapi" in result

    def test_returns_empty_when_no_overlap(self):
        user_skills = {"languages": {"rust": 1.0}, "topics": [], "top_skills": []}
        issue_skills = {"categories": {"frontend": ["react", "css"]}}
        result = matching_service.find_matching_skills(user_skills, issue_skills)
        assert result == []

    def test_capped_at_five_skills(self):
        user_skills = {
            "languages": {f"lang{i}": 0.5 for i in range(10)},
            "topics": [f"topic{i}" for i in range(10)],
            "top_skills": [f"skill{i}" for i in range(10)],
        }
        issue_skills = {"categories": {"all": [f"lang{i}" for i in range(10)]}}
        result = matching_service.find_matching_skills(user_skills, issue_skills)
        assert len(result) <= 5

    def test_empty_skills_returns_empty(self):
        assert matching_service.find_matching_skills({}, {}) == []

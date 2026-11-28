"""Issue ranking: one scoring function used by every code path.

Database matches, live GitHub results and personalised search all call
``score_issue`` exactly once per issue. Each factor is a number in [0, 1], or
``None`` when the data needed for it is missing (a live result has no vector;
a repository fetched without metadata has no star count). Missing factors are
left out and the remaining weights are rescaled, so an issue is not ranked
down for data we never had — only a small penalty applies, proportional to
the share of weight that was missing.

Weights are settings (``SCORE_WEIGHT_*``) so they can be tuned without a
code change.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

import numpy as np

from app.core.config import get_settings
from app.core.utils import parse_dt
from app.services import skill_service, taxonomy

FACTORS = (
    "semantic",
    "skill_overlap",
    "difficulty_fit",
    "repo_activity",
    "popularity",
    "freshness",
)

# Share of the total that depends on how much of the weight had data:
# total = weighted_mean * (1 - MISSING_DATA_PENALTY * missing_weight_share)
MISSING_DATA_PENALTY = 0.3

IDEAL_COMPLEXITY = {"beginner": 0.25, "intermediate": 0.5, "advanced": 0.75}

# Skill overlap when only the repository language (not the issue's own
# skills) matches the user.
LANGUAGE_ONLY_CAP = 0.6

QUALITY_STRONG = 0.75
QUALITY_GOOD = 0.55


def weights() -> Dict[str, float]:
    s = get_settings()
    return {
        "semantic": s.SCORE_WEIGHT_SEMANTIC,
        "skill_overlap": s.SCORE_WEIGHT_SKILL_OVERLAP,
        "difficulty_fit": s.SCORE_WEIGHT_DIFFICULTY_FIT,
        "repo_activity": s.SCORE_WEIGHT_REPO_ACTIVITY,
        "popularity": s.SCORE_WEIGHT_POPULARITY,
        "freshness": s.SCORE_WEIGHT_FRESHNESS,
    }


@dataclass
class ScoreBreakdown:
    total: float
    factors: Dict[str, Optional[float]]
    matched_skills: List[str] = field(default_factory=list)
    explanation: str = ""


# ── Helpers ───────────────────────────────────────────────────────────────


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _days_since(value: Any) -> Optional[int]:
    dt = parse_dt(value) if isinstance(value, str) else value
    if not isinstance(dt, datetime):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0, (datetime.now(timezone.utc) - dt).days)


def _clamp(x: float) -> float:
    return max(0.0, min(1.0, x))


def cosine_similarity(vec_a: Sequence[float] | None, vec_b: Sequence[float] | None) -> float:
    if vec_a is None or vec_b is None:
        return 0.0
    a = np.asarray(vec_a, dtype=np.float32)
    b = np.asarray(vec_b, dtype=np.float32)
    if a.shape != b.shape:
        return 0.0
    na, nb = np.linalg.norm(a), np.linalg.norm(b)
    if na == 0 or nb == 0:
        return 0.0
    return float(np.dot(a, b) / (na * nb))


# ── Factors ───────────────────────────────────────────────────────────────


def semantic_factor(user_vector, user_model, issue_vector, issue_model) -> Optional[float]:
    """Cosine similarity, only between vectors from the same embedding model."""
    if user_vector is None or issue_vector is None:
        return None
    if not user_model or user_model != issue_model:
        return None
    # An all-zero vector (no recognised skills in the text) carries no
    # information: unknown, not "dissimilar".
    if not np.any(np.asarray(user_vector)) or not np.any(np.asarray(issue_vector)):
        return None
    return _clamp(cosine_similarity(user_vector, issue_vector))


def issue_skills(issue: Any) -> set[str]:
    """Canonical skills an issue needs (stored analysis, else derived from its text)."""
    stored = skill_service.issue_skill_set(_get(issue, "required_skills"))
    if stored:
        return stored
    text = f"{_get(issue, 'title', '') or ''}\n{_get(issue, 'body', '') or ''}"
    derived = set(taxonomy.extract_skills(text))
    derived |= {c for c in (taxonomy.canonical(lb) for lb in _get(issue, "labels") or []) if c}
    return derived


def skill_overlap_factor(
    user_set: set[str], need: set[str], repo_language: Optional[str]
) -> tuple[Optional[float], List[str]]:
    """Share of the issue's skills the user has, blended with a repo-language match."""
    matched = sorted(need & user_set)
    coverage = len(matched) / len(need) if need else None
    lang = taxonomy.canonical(repo_language) if repo_language else None
    lang_match = None if lang is None else (1.0 if lang in user_set else 0.0)
    if lang is not None and lang in user_set and lang not in matched:
        matched.insert(0, lang)
    if coverage is None:
        if lang_match is None:
            return None, matched
        # Only the repository language is known: same ecosystem, weak evidence.
        return LANGUAGE_ONLY_CAP * lang_match, matched
    if lang_match is None:
        return coverage, matched
    return 0.6 * coverage + 0.4 * lang_match, matched


def estimated_complexity(issue: Any) -> Optional[float]:
    """Stored complexity, else a label-based estimate, else None."""
    required = _get(issue, "required_skills") or {}
    if isinstance(required, dict) and isinstance(required.get("complexity"), (int, float)):
        return float(required["complexity"])
    labels = {str(lb).lower() for lb in _get(issue, "labels") or []}
    if _get(issue, "is_good_first_issue") or "good first issue" in labels:
        return 0.3
    stored = _get(issue, "complexity_score")
    if isinstance(stored, (int, float)) and _get(issue, "id") is not None:
        return float(stored)
    return None


def difficulty_fit_factor(
    experience_level: Optional[str], complexity: Optional[float]
) -> Optional[float]:
    if complexity is None:
        return None
    ideal = IDEAL_COMPLEXITY.get(experience_level or "", 0.5)
    return _clamp(1.0 - abs(complexity - ideal) * 1.6)


def repo_activity_factor(repo: Any) -> Optional[float]:
    if _get(repo, "is_archived"):
        return 0.0
    days = _days_since(_get(repo, "pushed_at"))
    if days is None:
        return None
    if days <= 7:
        return 1.0
    if days <= 30:
        return 0.8
    if days <= 90:
        return 0.5
    if days <= 365:
        return 0.25
    return 0.1


def popularity_factor(repo: Any) -> Optional[float]:
    """Log-scaled stars and forks; None when the repo's metadata was never fetched."""
    stars = _get(repo, "stars")
    if stars is None:
        stars = _get(repo, "stargazers_count")
    if stars is None or (_get(repo, "pushed_at") is None and not stars):
        return None
    forks = _get(repo, "forks")
    if forks is None:
        forks = _get(repo, "forks_count") or 0
    star_part = _clamp(math.log10(stars + 1) / 4.5)  # ~31k stars -> 1.0
    fork_part = _clamp(math.log10(forks + 1) / 3.5)  # ~3k forks -> 1.0
    return round(0.8 * star_part + 0.2 * fork_part, 4)


def freshness_factor(issue: Any) -> Optional[float]:
    days = _days_since(_get(issue, "updated_at") or _get(issue, "created_at"))
    if days is None:
        return None
    if days <= 7:
        return 1.0
    if days <= 30:
        return 0.8
    if days <= 90:
        return 0.5
    if days <= 180:
        return 0.3
    return 0.15


# ── Combination ───────────────────────────────────────────────────────────


def combine(factors: Dict[str, Optional[float]], w: Optional[Dict[str, float]] = None) -> float:
    w = w or weights()
    total_weight = sum(w.get(k, 0.0) for k in FACTORS)
    have = {k: v for k, v in factors.items() if v is not None and w.get(k, 0.0) > 0}
    have_weight = sum(w[k] for k in have)
    if total_weight <= 0 or have_weight <= 0:
        return 0.0
    mean = sum(w[k] * v for k, v in have.items()) / have_weight
    missing_share = 1.0 - have_weight / total_weight
    return round(_clamp(mean * (1.0 - MISSING_DATA_PENALTY * missing_share)), 4)


def explain(breakdown: ScoreBreakdown, repo: Any) -> str:
    total, f = breakdown.total, breakdown.factors
    quality = (
        "Strong match"
        if total >= QUALITY_STRONG
        else "Good match"
        if total >= QUALITY_GOOD
        else "Partial match"
    )
    parts = [f"{quality} ({round(total * 100)}%)"]
    details: List[str] = []
    if breakdown.matched_skills:
        details.append("uses your " + ", ".join(breakdown.matched_skills[:3]))
    difficulty_fit = f.get("difficulty_fit")
    activity = f.get("repo_activity")
    popularity = f.get("popularity")
    freshness = f.get("freshness")
    if difficulty_fit is not None and difficulty_fit >= 0.75:
        details.append("fits your experience level")
    if activity is not None and activity >= 0.8:
        details.append("actively maintained")
    stars = _get(repo, "stars") or _get(repo, "stargazers_count")
    if popularity is not None and stars and stars >= 1000:
        details.append(f"{stars:,} stars")
    if freshness is not None and freshness >= 0.8:
        details.append("recently updated")
    if details:
        parts.append("— " + "; ".join(details))
    return " ".join(parts)


def score_issue(
    user_skills: Dict[str, Any] | None,
    issue: Any,
    repo: Any,
    user_vector: Sequence[float] | None = None,
    user_model: Optional[str] = None,
) -> ScoreBreakdown:
    """Score one issue for one user. ``issue``/``repo`` may be ORM rows or dicts."""
    fp = user_skills or {}
    overlap, matched = skill_overlap_factor(
        skill_service.user_skill_set(fp),
        issue_skills(issue),
        _get(repo, "primary_language") or _get(repo, "language"),
    )
    factors: Dict[str, Optional[float]] = {
        "semantic": semantic_factor(
            user_vector, user_model, _get(issue, "skill_vector"), _get(issue, "embedding_model")
        ),
        "skill_overlap": overlap,
        "difficulty_fit": difficulty_fit_factor(
            fp.get("experience_level"), estimated_complexity(issue)
        ),
        "repo_activity": repo_activity_factor(repo),
        "popularity": popularity_factor(repo),
        "freshness": freshness_factor(issue),
    }
    breakdown = ScoreBreakdown(total=combine(factors), factors=factors, matched_skills=matched[:5])
    breakdown.explanation = explain(breakdown, repo)
    return breakdown

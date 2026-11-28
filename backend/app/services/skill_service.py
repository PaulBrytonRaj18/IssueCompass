"""Skill fingerprints for users and required skills for issues.

All skill names go through ``app.services.taxonomy`` (whole-token matching,
one canonical name per skill).

Vectors are returned together with the name of the model that produced them.
Vectors from different models live in different spaces and must never be
compared, so:
  * with embeddings enabled, a failed Jina call yields ``(None, None)`` and the
    row is filled in later by the worker's re-embed job, instead of falling
    back to a hash vector;
  * with embeddings disabled, every vector is the deterministic hash vector
    (``HASH_MODEL``), so users and issues still share one space.
"""

import hashlib
import logging
from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np

from app.core.config import get_settings
from app.services import ai_service, taxonomy

logger = logging.getLogger(__name__)

SKILL_VECTOR_DIMS = 128
HASH_MODEL = "hash-v2"

# Retrieval tasks for asymmetric embeddings: a user profile or search query
# looks for issues ("passages").
TASK_QUERY = "retrieval.query"
TASK_PASSAGE = "retrieval.passage"

Vector = Optional[List[float]]


def _stable_hash(text: str, modulus: int) -> int:
    """Deterministic stable hash for consistent vector positions."""
    return int(hashlib.md5(text.encode()).hexdigest()[:8], 16) % modulus


def current_embedding_model() -> str:
    """Name of the model new vectors are produced with."""
    if ai_service.EMBEDDINGS_ENABLED:
        s = get_settings()
        return f"{s.JINA_EMBED_MODEL}:{s.JINA_EMBED_DIMS}"
    return HASH_MODEL


# ── Hash vectors (embeddings disabled) ────────────────────────────────────


def _hash_vector(weighted_skills: Dict[str, float]) -> List[float]:
    """128-d vector from canonical skills: 0-95 skill buckets, 96+ categories."""
    vector = np.zeros(SKILL_VECTOR_DIMS, dtype=np.float32)
    for skill, weight in weighted_skills.items():
        idx = _stable_hash(skill, 96)
        vector[idx] = max(vector[idx], float(weight))
    for i, cat in enumerate(taxonomy.CATEGORIES):
        members = taxonomy.categories_for(weighted_skills).get(cat, [])
        if members:
            vector[96 + i] = min(len(members) / 4.0, 1.0)
    norm = np.linalg.norm(vector)
    if norm > 0:
        vector = vector / norm
    return vector.tolist()


def _fingerprint_skill_weights(fingerprint: Dict[str, Any]) -> Dict[str, float]:
    weights: Dict[str, float] = {}
    for lang, score in (fingerprint.get("languages") or {}).items():
        name = taxonomy.canonical(lang) or lang.lower()
        weights[name] = max(weights.get(name, 0.0), 0.4 + 0.6 * float(score or 0))
    for term in list(fingerprint.get("top_skills") or []) + list(fingerprint.get("topics") or []):
        name = taxonomy.canonical(term) or str(term).lower()
        weights.setdefault(name, 0.6)
    return weights


def _issue_skill_weights(
    title: str | None,
    body: str | None,
    labels: Iterable[str] | None,
    skills: Iterable[str] | None = None,
) -> Dict[str, float]:
    weights: Dict[str, float] = {}
    for term in skills or []:
        name = taxonomy.canonical(term) or str(term).lower()
        weights[name] = 0.9  # already-extracted requirements (LLM or taxonomy)
    for name in taxonomy.extract_skills(f"{title or ''}\n{body or ''}"):
        weights[name] = 0.8
    for name in taxonomy.extract_skills(title or ""):
        weights[name] = 1.0  # the title is the strongest signal
    for label in labels or []:
        label_skill = taxonomy.canonical(label)
        if label_skill:
            weights.setdefault(label_skill, 0.7)
    return weights


# ── Embedding entry points ────────────────────────────────────────────────


async def _embed(text: str, task: str) -> Tuple[Vector, Optional[str]]:
    vector = await ai_service.generate_embedding(text, task=task)
    if vector is None:
        return None, None
    return vector, current_embedding_model()


def _fingerprint_summary(fingerprint: Dict[str, Any]) -> str:
    parts = []
    languages = fingerprint.get("languages") or {}
    if languages:
        top = sorted(languages.items(), key=lambda kv: -kv[1])[:5]
        parts.append("Languages: " + ", ".join(lang for lang, _ in top))
    if fingerprint.get("top_skills"):
        parts.append("Skills: " + ", ".join(fingerprint["top_skills"][:10]))
    if fingerprint.get("topics"):
        parts.append("Topics: " + ", ".join(fingerprint["topics"][:10]))
    if fingerprint.get("categories"):
        parts.append("Areas: " + ", ".join(fingerprint["categories"].keys()))
    if fingerprint.get("experience_level"):
        parts.append(f"Experience: {fingerprint['experience_level']}")
    return ". ".join(parts)


async def skill_fingerprint_to_vector(fingerprint: Dict[str, Any]) -> Tuple[Vector, Optional[str]]:
    """(vector, model) for a user's fingerprint; (None, None) if embedding failed."""
    if ai_service.EMBEDDINGS_ENABLED:
        summary = _fingerprint_summary(fingerprint)
        if not summary:
            return None, None
        return await _embed(summary, TASK_QUERY)
    return _hash_vector(_fingerprint_skill_weights(fingerprint)), HASH_MODEL


async def issue_text_to_vector(
    title: str | None,
    body: str | None,
    labels: List[str] | None,
    skills: List[str] | None = None,
) -> Tuple[Vector, Optional[str]]:
    """(vector, model) for an issue; (None, None) if embedding failed.

    ``skills`` (the issue's extracted requirements) feed the hash vector; the
    embedding model reads the text itself.
    """
    if ai_service.EMBEDDINGS_ENABLED:
        text = f"{title or ''}\n{body or ''}\nLabels: {', '.join(labels or [])}"[:2000]
        if not text.strip():
            return None, None
        return await _embed(text, TASK_PASSAGE)
    return _hash_vector(_issue_skill_weights(title, body, labels, skills)), HASH_MODEL


async def query_to_vector(text: str) -> Tuple[Vector, Optional[str]]:
    """(vector, model) for a search query, comparable with issue vectors."""
    if not text.strip():
        return None, None
    if ai_service.EMBEDDINGS_ENABLED:
        return await _embed(text, TASK_QUERY)
    weights = {name: 1.0 for name in taxonomy.extract_skills(text, allow_ambiguous=True)}
    if not weights:
        # An all-zero vector would rank rows by meaningless distances.
        return None, None
    return _hash_vector(weights), HASH_MODEL


# ── User fingerprint ──────────────────────────────────────────────────────


def _own_repos(repos: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [r for r in repos if not r.get("fork")]


def _language_weights(
    repos: List[Dict[str, Any]],
    languages_map: Optional[Dict[str, Dict[str, int]]] = None,
) -> Dict[str, float]:
    """Language share across own repos, keyed by GitHub's language name (lowercase)."""
    totals: Dict[str, int] = {}
    for repo in _own_repos(repos):
        lang = repo.get("language")
        if lang:
            totals[lang.lower()] = totals.get(lang.lower(), 0) + 1
    for repo_langs in (languages_map or {}).values():
        for lang, size in repo_langs.items():
            totals[lang.lower()] = totals.get(lang.lower(), 0) + max(1, size // 10000)
    total = sum(totals.values()) or 1
    return {lang: round(n / total, 3) for lang, n in sorted(totals.items(), key=lambda kv: -kv[1])}


def _experience_level(total_repos: int) -> str:
    if total_repos < 5:
        return "beginner"
    if total_repos < 20:
        return "intermediate"
    return "advanced"


async def build_skill_fingerprint(
    repos: List[Dict[str, Any]],
    languages_map: Optional[Dict[str, Dict[str, int]]] = None,
) -> Dict[str, Any]:
    """Structured skill fingerprint from a user's repositories.

    Language shares and counts are always computed from the data; the LLM
    (when enabled) contributes extra skills and the experience level.
    """
    own = _own_repos(repos)
    languages = _language_weights(repos, languages_map)

    topic_counts: Dict[str, int] = {}
    for repo in own:
        for topic in repo.get("topics") or []:
            topic_counts[topic.lower()] = topic_counts.get(topic.lower(), 0) + 1
    topics = [t for t, _ in sorted(topic_counts.items(), key=lambda kv: -kv[1])][:20]

    # Skills from structured data, ranked by evidence.
    skill_scores: Dict[str, float] = {}
    for lang, share in languages.items():
        name = taxonomy.canonical(lang) or lang
        skill_scores[name] = skill_scores.get(name, 0.0) + 1.0 + share * 5
    for topic, count in topic_counts.items():
        topic_skill = taxonomy.canonical(topic)
        if topic_skill:
            skill_scores[topic_skill] = skill_scores.get(topic_skill, 0.0) + count
    for repo in own:
        for name in taxonomy.extract_skills(repo.get("description") or ""):
            skill_scores[name] = skill_scores.get(name, 0.0) + 0.5

    experience = _experience_level(len(own))

    if ai_service.AI_ENABLED and own:
        try:
            ai = await ai_service.analyze_skills_with_ai(repos)
        except Exception as exc:
            logger.warning("AI skill analysis failed, using repository data only: %s", exc)
            ai = None
        if ai:
            for term in ai.get("top_skills") or []:
                if isinstance(term, str) and term.strip():
                    name = taxonomy.canonical(term) or term.strip().lower()
                    skill_scores[name] = skill_scores.get(name, 0.0) + 2.0
            for terms in (ai.get("categories") or {}).values():
                for term in terms if isinstance(terms, list) else []:
                    cat_skill = taxonomy.canonical(term) if isinstance(term, str) else None
                    if cat_skill:
                        skill_scores[cat_skill] = skill_scores.get(cat_skill, 0.0) + 1.0
            if ai.get("experience_level") in ("beginner", "intermediate", "advanced"):
                experience = ai["experience_level"]
                if len(own) < 5 and experience == "advanced":
                    experience = "intermediate"

    top_skills = [s for s, _ in sorted(skill_scores.items(), key=lambda kv: -kv[1])][:15]
    known = [s for s in skill_scores if taxonomy.get(s)]

    return {
        "languages": languages,
        "topics": topics,
        "categories": taxonomy.categories_for(known),
        "experience_level": experience,
        "top_skills": top_skills,
        "total_repos": len(own),
        "total_stars_received": sum(r.get("stargazers_count", 0) or 0 for r in own),
    }


def user_skill_set(fingerprint: Dict[str, Any]) -> set[str]:
    """Canonical skills a user has, for overlap scoring."""
    fp = fingerprint or {}
    return (
        taxonomy.normalize((fp.get("languages") or {}).keys())
        | taxonomy.normalize(fp.get("top_skills") or [])
        | taxonomy.normalize(fp.get("topics") or [])
    )


# ── Issue requirements ────────────────────────────────────────────────────

_SIMPLE_PHRASES = (
    "beginner",
    "easy",
    "simple",
    "starter",
    "good first issue",
    "good-first-issue",
    "first-timers-only",
    "low hanging fruit",
    "trivial",
    "typo",
    "documentation",
    "docs",
    "junior",
    "entry-level",
    "quick fix",
    "small",
    "minor",
)
_COMPLEX_PHRASES = (
    "complex",
    "advanced",
    "difficult",
    "expert",
    "hard",
    "challenging",
    "major",
    "architecture",
    "performance",
    "security",
    "refactor",
    "rewrite",
    "complicated",
    "concurrency",
    "race condition",
    "memory leak",
    "breaking change",
)


def _count_phrases(tokens: List[str], phrases: Iterable[str]) -> int:
    joined = f" {' '.join(tokens)} "
    return sum(1 for p in phrases if f" {' '.join(taxonomy.tokenize(p))} " in joined)


def _compute_complexity(title: str, body: str, labels: List[str] | None) -> float:
    tokens = taxonomy.tokenize(f"{title or ''} {body or ''} {' '.join(labels or [])}")
    net = _count_phrases(tokens, _COMPLEX_PHRASES) - _count_phrases(tokens, _SIMPLE_PHRASES)
    if net > 2:
        return 0.8
    if net < -1:
        return 0.2
    if len(tokens) > 300:
        return 0.65
    if len(tokens) < 30:
        return 0.35
    return 0.5


async def extract_required_skills(
    title: str, body: str, labels: List[str] | None
) -> Dict[str, Any]:
    """Skills an issue needs. Uses the LLM when enabled, else the taxonomy."""
    skills = list(_issue_skill_weights(title, body, labels).keys())
    complexity = _compute_complexity(title, body, labels)
    result: Dict[str, Any] = {"labels": labels or []}

    if ai_service.AI_ENABLED:
        try:
            ai = await ai_service.analyze_issue_with_ai(title, body, labels or [])
        except Exception as exc:
            logger.warning("AI issue analysis failed, using taxonomy only: %s", exc)
            ai = None
        if ai:
            for term in ai.get("skills") or []:
                if isinstance(term, str) and term.strip():
                    name = taxonomy.canonical(term) or term.strip().lower()
                    if name not in skills:
                        skills.append(name)
            if isinstance(ai.get("complexity"), (int, float)):
                complexity = max(0.0, min(1.0, float(ai["complexity"])))
            result["effort"] = ai.get("effort_estimate", "medium")
            result["issue_type"] = ai.get("issue_type", "other")

    result.update(
        {
            "skills": skills[:15],
            "categories": taxonomy.categories_for(skills),
            "languages": taxonomy.languages_for(skills),
            "complexity": complexity,
        }
    )
    return result


def issue_skill_set(required_skills: Dict[str, Any] | None) -> set[str]:
    """Canonical skills an issue needs, for overlap scoring."""
    req = required_skills or {}
    skills = taxonomy.normalize(req.get("skills") or [])
    for members in (req.get("categories") or {}).values():
        if isinstance(members, list):
            skills |= taxonomy.normalize(members)
    return skills

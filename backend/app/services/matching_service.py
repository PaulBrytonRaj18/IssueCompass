"""Personalised issue matching: indexed issues + live GitHub results.

Pipeline for one request:
  1. Candidates from PostgreSQL: nearest neighbours by pgvector distance
     (only issues embedded with the user's embedding model), topped up with
     recent issues in the user's languages so users without a vector still
     get results.
  2. Live candidates from GitHub search, enriched with metadata of
     repositories already in the database.
  3. Every candidate is scored once by ``scoring_service.score_issue``.
  4. Live results that score well are queued for the worker to store, so
     they become saveable and get full metadata next time.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import cache_get, cache_set
from app.core.config import get_settings
from app.core.database import tune_vector_search
from app.models.models import Issue, Repository, User
from app.services import scoring_service, taxonomy
from app.services.scoring_service import cosine_similarity  # noqa: F401  (re-export)

logger = logging.getLogger("issuecompass.matching")

LIVE_MATCH_CACHE_TTL = 180  # seconds

# Candidate pool sizes for the database stage.
VECTOR_CANDIDATES = 300
LANGUAGE_CANDIDATES = 200

DIFFICULTY_RANGES = {
    "beginner": (0.0, 0.4),
    "intermediate": (0.4, 0.7),
    "advanced": (0.7, 1.0),
}


def find_matching_skills(user_skills: Dict[str, Any], issue_skills: Dict[str, Any]) -> List[str]:
    """Skills the user has that the issue needs (canonical names)."""
    from app.services import skill_service

    have = skill_service.user_skill_set(user_skills or {})
    need = skill_service.issue_skill_set(issue_skills or {})
    return sorted(have & need)[:5]


def _fingerprint_cache_key(
    skill_json: dict, user_id: int | None = None, filters: dict | None = None
) -> str:
    """
    Deterministic Redis key for a user's ranked match list.

    Includes the user id (DB ranking uses the user's own vector), the
    request filters (a filtered request must never get an unfiltered list),
    and a hash of the fingerprint (re-analysis changes the key, so stale
    matches are never served after a profile update).
    """
    canonical_json = json.dumps(
        {"skills": skill_json, "filters": filters or {}},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    digest = hashlib.md5(canonical_json.encode()).hexdigest()[:16]
    return f"live_matches:{user_id if user_id is not None else 'anon'}:{digest}"


# Keeps references to fire-and-forget tasks so they are not garbage-collected
# before they finish (asyncio holds only weak references to running tasks).
_background_tasks: set[asyncio.Task] = set()


def _spawn_background(coro) -> None:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


def _live_search_plan(filters: dict) -> tuple[bool, list[str] | None]:
    """Decide whether live GitHub results can honour ``filters``.

    Returns (include_live, labels_to_search). Live issues have no complexity
    score yet, so intermediate/advanced difficulty filters exclude them;
    beginner maps to "good first issue".
    """
    difficulty = filters.get("difficulty")
    if difficulty in ("intermediate", "advanced"):
        return False, None
    labels: list[str] = []
    if filters.get("is_good_first_issue") or difficulty == "beginner":
        labels.append("good first issue")
    if filters.get("is_help_wanted"):
        labels.append("help wanted")
    return True, labels or None


def _live_match_passes_filters(match: dict, filters: dict) -> bool:
    issue = match["issue"]
    if filters.get("is_good_first_issue") and not issue.get("is_good_first_issue"):
        return False
    if filters.get("is_help_wanted") and not issue.get("is_help_wanted"):
        return False
    if filters.get("difficulty") == "beginner" and not issue.get("is_good_first_issue"):
        return False
    language = filters.get("language")
    if language:
        repo_lang = match["repository"].get("primary_language") or ""

        def _canon(name: str) -> str:
            return taxonomy.canonical(name) or name.strip().lower()

        if _canon(repo_lang) != _canon(language):
            return False
    return True


# ── Live result shaping ───────────────────────────────────────────────────


def _convert_raw_issue_to_match_dict(raw_issue: dict, raw_repo: dict) -> dict:
    """Raw GitHub search item -> internal match dict (scored later)."""
    labels = [lbl["name"] for lbl in raw_issue.get("labels", [])]
    lowered = [label.lower() for label in labels]
    full_name = raw_repo.get("full_name") or ""
    return {
        "issue": {
            "id": None,
            "github_id": raw_issue.get("id"),
            "number": raw_issue.get("number"),
            "title": raw_issue.get("title", ""),
            "body": (raw_issue.get("body") or "")[:2000],
            "html_url": raw_issue.get("html_url", ""),
            "state": "open",
            "labels": labels,
            "is_good_first_issue": "good first issue" in lowered,
            "is_help_wanted": "help wanted" in lowered,
            "required_skills": {},
            "complexity_score": 0.5,
            "comments": raw_issue.get("comments", 0),
            "created_at": raw_issue.get("created_at"),
            "updated_at": raw_issue.get("updated_at"),
        },
        "repository": {
            "id": None,
            "full_name": full_name,
            "name": raw_repo.get("name") or (full_name.split("/")[-1] if full_name else ""),
            "description": raw_repo.get("description"),
            "owner_login": (raw_repo.get("owner") or {}).get("login")
            or (full_name.split("/")[0] if full_name else ""),
            "html_url": raw_repo.get("html_url", ""),
            # None = unknown (search results carry no repository metadata)
            "stars": raw_repo.get("stargazers_count"),
            "forks": raw_repo.get("forks_count"),
            "primary_language": raw_repo.get("language"),
            "topics": raw_repo.get("topics") or [],
            "pushed_at": raw_repo.get("pushed_at"),
            "is_archived": bool(raw_repo.get("archived", False)),
        },
        "_is_live": True,
        "_raw_github_id": raw_issue.get("id"),
        "_raw": {k: v for k, v in raw_issue.items() if k != "_repo"},
        "is_live_result": True,
        "live_fetched_at": datetime.now(timezone.utc).isoformat(),
    }


async def _enrich_live_repositories(db: AsyncSession, live: list[dict]) -> None:
    """Fill live results' repository metadata from repositories we already store."""
    names = {m["repository"]["full_name"] for m in live if m["repository"]["full_name"]}
    if not names:
        return
    rows = (await db.execute(select(Repository).where(Repository.full_name.in_(names)))).scalars()
    known = {r.full_name: r for r in rows}
    for match in live:
        repo = known.get(match["repository"]["full_name"])
        if repo is None:
            continue
        match["repository"].update(
            {
                "id": repo.id,
                "description": repo.description,
                "stars": repo.stars,
                "forks": repo.forks,
                "primary_language": repo.primary_language
                or match["repository"]["primary_language"],
                "topics": repo.topics or [],
                "pushed_at": repo.pushed_at,
                "is_archived": repo.is_archived,
            }
        )


# ── Candidate selection ───────────────────────────────────────────────────


def _filtered_issue_query(filters: dict):
    stmt = (
        select(Issue, Repository)
        .join(Repository, Issue.repository_id == Repository.id)
        .where(Issue.state == "open", Repository.is_archived.is_(False))
    )
    if filters.get("language"):
        stmt = stmt.where(Repository.primary_language.ilike(filters["language"]))
    if filters.get("is_good_first_issue"):
        stmt = stmt.where(Issue.is_good_first_issue.is_(True))
    if filters.get("is_help_wanted"):
        stmt = stmt.where(Issue.is_help_wanted.is_(True))
    if filters.get("difficulty"):
        lo, hi = DIFFICULTY_RANGES.get(filters["difficulty"], (0.0, 1.0))
        stmt = stmt.where(Issue.complexity_score.between(lo, hi))
    return stmt


def _user_github_languages(skill_json: dict, limit: int = 5) -> list[str]:
    langs = sorted((skill_json.get("languages") or {}).items(), key=lambda kv: -kv[1])[:limit]
    names = []
    for lang, _ in langs:
        names.append(taxonomy.github_language(lang) or lang)
    return names


async def _get_db_candidates(db: AsyncSession, user: User, filters: dict) -> list[tuple]:
    """(Issue, Repository) rows worth scoring for this user."""
    rows: list[tuple] = []
    seen: set[int] = set()

    if user.skill_vector is not None and user.embedding_model:
        # Nearest neighbours via pgvector (uses the HNSW index on open issues).
        await tune_vector_search(db)
        stmt = (
            _filtered_issue_query(filters)
            .where(
                Issue.skill_vector.isnot(None),
                Issue.embedding_model == user.embedding_model,
            )
            .order_by(Issue.skill_vector.cosine_distance(user.skill_vector))
            .limit(VECTOR_CANDIDATES)
        )
        for issue, repo in (await db.execute(stmt)).all():
            seen.add(issue.id)
            rows.append((issue, repo))

    languages = _user_github_languages(user.skill_json or {})
    if languages:
        stmt = (
            _filtered_issue_query(filters)
            .where(or_(*[Repository.primary_language.ilike(lang) for lang in languages]))
            .order_by(Issue.updated_at.desc().nullslast())
            .limit(LANGUAGE_CANDIDATES)
        )
        for issue, repo in (await db.execute(stmt)).all():
            if issue.id not in seen:
                seen.add(issue.id)
                rows.append((issue, repo))
    return rows


def _scored_db_match(issue: Issue, repo: Repository, user: User) -> dict:
    breakdown = scoring_service.score_issue(
        user.skill_json, issue, repo, user.skill_vector, user.embedding_model
    )
    return {
        "issue": issue,
        "repository": repo,
        "match_score": breakdown.total,
        "matching_skills": breakdown.matched_skills,
        "why_matched": breakdown.explanation,
        "_is_live": False,
        "_raw_github_id": issue.github_id,
        "is_live_result": False,
        "live_fetched_at": None,
    }


async def _get_db_matched_issues(db: AsyncSession, user: User, filters: dict) -> list[dict]:
    matches = []
    for issue, repo in await _get_db_candidates(db, user, filters):
        try:
            matches.append(_scored_db_match(issue, repo, user))
        except Exception as exc:
            logger.warning("Skipping issue github_id=%s: scoring error %s", issue.github_id, exc)
    return matches


async def _get_live_matched_issues(
    skill_json: dict,
    github_service_instance,
    filters: dict | None = None,
) -> list[dict]:
    """Live GitHub candidates (unscored), filtered like the DB query."""
    filters = filters or {}
    if not skill_json or github_service_instance is None:
        return []
    include_live, labels = _live_search_plan(filters)
    if not include_live:
        return []
    try:
        raw_issues = await github_service_instance.fetch_live_issues_for_user(
            skill_json=skill_json,
            per_language_limit=15,
            max_queries=8,
            language=filters.get("language"),
            labels=labels,
        )
    except Exception as exc:
        logger.warning("Live GitHub fetch failed: %s", exc)
        return []

    matches = []
    for raw_issue in raw_issues:
        if raw_issue.get("pull_request"):
            continue
        match = _convert_raw_issue_to_match_dict(raw_issue, raw_issue.get("_repo") or {})
        if _live_match_passes_filters(match, filters):
            matches.append(match)
    return matches


def _score_live(match: dict, user: User) -> None:
    breakdown = scoring_service.score_issue(
        user.skill_json,
        match["issue"],
        match["repository"],
        user.skill_vector,
        user.embedding_model,
    )
    match["match_score"] = breakdown.total
    match["matching_skills"] = breakdown.matched_skills
    match["why_matched"] = breakdown.explanation + " (live from GitHub)"
    # Response models need integers; None meant "unknown" only for scoring.
    match["repository"]["stars"] = match["repository"].get("stars") or 0


async def _queue_live_for_storage(live: list[dict]) -> None:
    threshold = get_settings().PERSIST_LIVE_SCORE_THRESHOLD
    items = [m["_raw"] for m in live if m.get("match_score", 0) >= threshold and m.get("_raw")]
    if not items:
        return
    from app.core import queue

    try:
        await queue.enqueue("store_issue_items", items)
    except queue.QueueUnavailableError:
        logger.info("Queue unavailable; %d live issues not stored this time", len(items))


async def get_matched_issues(
    db: AsyncSession,
    user: User,
    limit: int = 20,
    offset: int = 0,
    filters: dict | None = None,
    github_service_instance=None,
    cache=None,
) -> list[dict]:
    """Personalised, ranked issue matches for a user (see module docstring)."""
    filters = filters or {}
    skill_json = user.skill_json or {}

    cache_key = _fingerprint_cache_key(skill_json, user_id=user.id, filters=filters)
    if cache:
        try:
            cached = await cache_get(cache_key)
            if cached:
                return cached[offset : offset + limit]
        except Exception as exc:
            logger.warning("Redis cache read failed: %s", exc)

    db_task = asyncio.create_task(_get_db_matched_issues(db, user, filters))
    live_task = asyncio.create_task(
        _get_live_matched_issues(skill_json, github_service_instance, filters)
    )
    db_result: list[dict] | BaseException
    live_result: list[dict] | BaseException
    db_result, live_result = await asyncio.gather(db_task, live_task, return_exceptions=True)

    db_results: list[dict] = []
    if isinstance(db_result, BaseException):
        logger.error("DB matching failed: %s", db_result)
    else:
        db_results = db_result
    live_results: list[dict] = [] if isinstance(live_result, BaseException) else live_result
    if isinstance(live_result, BaseException):
        logger.error("Live GitHub matching failed: %s", live_result)

    # DB results win when the same issue appears in both.
    db_ids = {r["_raw_github_id"] for r in db_results if r.get("_raw_github_id") is not None}
    unique_live = [r for r in live_results if r.get("_raw_github_id") not in db_ids]

    if unique_live:
        try:
            await _enrich_live_repositories(db, unique_live)
        except Exception as exc:
            logger.warning("Live repository enrichment failed: %s", exc)
        for match in unique_live:
            _score_live(match, user)
        _spawn_background(_queue_live_for_storage(unique_live))

    all_matches = sorted(db_results + unique_live, key=lambda m: m["match_score"], reverse=True)

    if cache and all_matches:
        try:
            serialisable = []
            for m in all_matches:
                entry = {k: v for k, v in m.items() if k != "_raw"}
                if isinstance(entry.get("issue"), Issue):
                    entry["issue"] = _issue_orm_to_dict(entry["issue"])
                if isinstance(entry.get("repository"), Repository):
                    entry["repository"] = _repo_orm_to_dict(entry["repository"])
                serialisable.append(entry)
            await cache_set(cache_key, serialisable, ttl=LIVE_MATCH_CACHE_TTL)
        except Exception as exc:
            logger.warning("Redis cache write failed: %s", exc)

    return all_matches[offset : offset + limit]


def _issue_orm_to_dict(issue: Issue) -> dict:
    return {
        "id": issue.id,
        "github_id": issue.github_id,
        "number": issue.number,
        "title": issue.title,
        "body": issue.body,
        "html_url": issue.html_url,
        "state": issue.state,
        "labels": issue.labels,
        "is_good_first_issue": issue.is_good_first_issue,
        "is_help_wanted": issue.is_help_wanted,
        "required_skills": issue.required_skills,
        "complexity_score": issue.complexity_score,
        "comments": issue.comments,
        "created_at": issue.created_at.isoformat() if issue.created_at else None,
    }


def _repo_orm_to_dict(repo: Repository) -> dict:
    return {
        "id": repo.id,
        "full_name": repo.full_name,
        "name": repo.name,
        "description": repo.description,
        "owner_login": repo.owner_login,
        "html_url": repo.html_url,
        "stars": repo.stars,
        "primary_language": repo.primary_language,
        "topics": repo.topics,
    }

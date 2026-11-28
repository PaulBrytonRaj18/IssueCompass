"""ARQ background worker — every database write that talks to GitHub runs here.

Run with:  arq app.worker.WorkerSettings
Or via:    python -m app.worker

Jobs
  index_issues_task        cron, every 6h: search GitHub for good-first-issue /
                           help-wanted issues in the languages users know
  sync_open_issues_task    cron, every 2h: refresh state, comments, labels of
                           stored open issues (closed issues are marked closed)
  reembed_task             cron, hourly: (re)compute vectors that are missing
                           or were made with another embedding model
  cleanup_stale_issues_task cron, daily: delete closed or long-inactive issues
                           that nobody has saved
  full_index / index_language_issues   on demand (admin /issues/index)
  store_issue_items        on demand: store live results that scored well
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from arq import cron
from arq.connections import RedisSettings
from sqlalchemy import and_, delete, exists, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.cache import close_redis, init_redis
from app.core.config import get_settings
from app.core.database import AsyncSessionLocal
from app.core.database import engine as db_engine
from app.core.utils import parse_dt
from app.models.models import Issue, Repository, SavedIssue, User
from app.services import github_service, skill_service

logger = logging.getLogger("issuecompass.worker")

settings = get_settings()

DEFAULT_LANGUAGES = ["python", "javascript", "typescript", "go", "rust"]
BASE_LANGUAGES = DEFAULT_LANGUAGES + ["java", "cpp", "ruby", "php", "swift"]
INDEX_LABELS = ["good first issue", "help wanted"]

REPO_METADATA_MAX_AGE = timedelta(days=1)
ANALYSIS_CONCURRENCY = 5
SYNC_BATCH = 200
REEMBED_BATCH = 100
STALE_AFTER_DAYS = 30


async def startup(ctx):
    logger.info("ARQ worker started")
    await init_redis()


async def shutdown(ctx):
    logger.info("ARQ worker shutting down")
    await close_redis()
    from app.core.database import _pool_label

    logger.info("DB: disposing engine (%s)", _pool_label)
    await db_engine.dispose()


# ── Storing issues ────────────────────────────────────────────────────────


def _labels(item: Dict[str, Any]) -> List[str]:
    return [lb["name"] for lb in item.get("labels", []) if isinstance(lb, dict) and lb.get("name")]


async def _upsert_repositories(db, full_names: List[str]) -> Dict[str, Repository]:
    """Repositories for ``full_names`` with fresh GitHub metadata.

    Repositories already stored and refreshed within REPO_METADATA_MAX_AGE
    are reused; the rest are fetched in one batch. Repositories GitHub
    can't return are left out, and so are their issues.
    """
    existing = {
        r.full_name: r
        for r in (
            await db.execute(select(Repository).where(Repository.full_name.in_(full_names)))
        ).scalars()
    }
    now = datetime.now(timezone.utc)
    stale = [
        n
        for n in full_names
        if n not in existing
        or existing[n].last_indexed is None
        or existing[n].pushed_at is None
        or now - existing[n].last_indexed > REPO_METADATA_MAX_AGE
    ]
    metadata = await github_service.fetch_repositories(stale) if stale else {}

    for full_name, meta in metadata.items():
        values = {
            "github_id": meta["github_id"],
            "full_name": meta["full_name"],
            "name": meta["name"],
            "owner_login": meta["owner_login"],
            "description": meta["description"],
            "html_url": meta["html_url"],
            "stars": meta["stars"],
            "forks": meta["forks"],
            "is_archived": meta["is_archived"],
            "pushed_at": parse_dt(meta["pushed_at"]),
            "primary_language": meta["primary_language"],
            "topics": meta["topics"],
            "last_indexed": now,
        }
        repo = existing.get(full_name)
        if repo is not None:
            for key, value in values.items():
                setattr(repo, key, value)
        else:
            stmt = pg_insert(Repository).values(**values)
            stmt = stmt.on_conflict_do_update(
                index_elements=["github_id"],
                set_={k: stmt.excluded[k] for k in values if k != "github_id"},
            )
            await db.execute(stmt)
    await db.flush()

    rows = (
        await db.execute(select(Repository).where(Repository.full_name.in_(full_names)))
    ).scalars()
    return {r.full_name: r for r in rows}


async def store_issue_items(ctx, items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Store GitHub search-API issue items (new) or refresh them (existing).

    Shared by the indexer and by live results queued from /issues/matches.
    """
    parsed = []
    for item in items:
        if item.get("pull_request") or not item.get("id"):
            continue
        full_name = github_service.repo_full_name_from_url(item.get("repository_url", ""))
        if full_name:
            parsed.append((item, full_name))
    if not parsed:
        return {"stored": 0, "refreshed": 0, "skipped": 0}

    async with AsyncSessionLocal() as db:
        try:
            repo_map = await _upsert_repositories(db, sorted({fn for _, fn in parsed}))

            ids = [item["id"] for item, _ in parsed]
            existing = {
                i.github_id: i
                for i in (await db.execute(select(Issue).where(Issue.github_id.in_(ids)))).scalars()
            }

            refreshed = 0
            to_create = []
            skipped = 0
            for item, full_name in parsed:
                issue = existing.get(item["id"])
                if issue is not None:
                    issue.state = item.get("state", issue.state)
                    issue.comments = item.get("comments", issue.comments)
                    issue.labels = _labels(item)
                    issue.updated_at = parse_dt(item.get("updated_at")) or issue.updated_at
                    issue.last_synced_at = datetime.now(timezone.utc)
                    refreshed += 1
                elif full_name in repo_map:
                    to_create.append((item, repo_map[full_name]))
                else:
                    skipped += 1

            sem = asyncio.Semaphore(ANALYSIS_CONCURRENCY)

            async def analyse(item):
                async with sem:
                    title, body, labels = (
                        item.get("title", ""),
                        item.get("body") or "",
                        _labels(item),
                    )
                    required = await skill_service.extract_required_skills(title, body, labels)
                    vector, model = await skill_service.issue_text_to_vector(
                        title, body, labels, required.get("skills")
                    )
                    return required, vector, model

            analyses = await asyncio.gather(*[analyse(item) for item, _ in to_create])

            rows = []
            now = datetime.now(timezone.utc)
            for (item, repo), (required, vector, model) in zip(to_create, analyses):
                labels = _labels(item)
                lowered = [lb.lower() for lb in labels]
                rows.append(
                    {
                        "github_id": item["id"],
                        "number": item["number"],
                        "title": (item.get("title") or "")[:500],
                        "body": (item.get("body") or "")[:2000] or None,
                        "html_url": item["html_url"],
                        "state": item.get("state", "open"),
                        "labels": labels,
                        "is_good_first_issue": any("good first" in lb for lb in lowered),
                        "is_help_wanted": any("help wanted" in lb for lb in lowered),
                        "required_skills": required,
                        "skill_vector": vector,
                        "embedding_model": model,
                        "complexity_score": required.get("complexity", 0.5),
                        "comments": item.get("comments", 0),
                        "author_login": (item.get("user") or {}).get("login"),
                        "created_at": parse_dt(item.get("created_at")),
                        "updated_at": parse_dt(item.get("updated_at")),
                        "last_synced_at": now,
                        "repository_id": repo.id,
                    }
                )
            if rows:
                stmt = (
                    pg_insert(Issue)
                    .values(rows)
                    .on_conflict_do_nothing(index_elements=["github_id"])
                )
                await db.execute(stmt)
            await db.commit()
        except Exception:
            await db.rollback()
            raise

    logger.info("Stored %d new issues, refreshed %d, skipped %d", len(rows), refreshed, skipped)
    return {"stored": len(rows), "refreshed": refreshed, "skipped": skipped}


async def index_language_issues(ctx, language: str, label: str = "good first issue"):
    """Index issues for one language + label."""
    logger.info("Indexing %s / %s", language, label)
    try:
        result = await github_service.search_issues_global(
            language=language, label=label, per_page=50
        )
        summary = await store_issue_items(ctx, result.get("items", []))
    except Exception as exc:
        logger.error("Indexing error %s/%s: %s", language, label, exc)
        return {"language": language, "label": label, "indexed": 0, "error": str(exc)}
    return {"language": language, "label": label, "indexed": summary["stored"], **summary}


async def full_index(ctx, languages: Optional[list] = None):
    """Index the given languages with both labels."""
    if languages is None:
        languages = DEFAULT_LANGUAGES
    sem = asyncio.Semaphore(3)

    async def run_with_limit(lang, label):
        async with sem:
            return await index_language_issues(ctx, lang, label)

    results = await asyncio.gather(
        *[run_with_limit(lang, label) for lang in languages for label in INDEX_LABELS]
    )
    total = sum(r.get("indexed", 0) for r in results)
    logger.info("Full index complete: %d items indexed", total)

    from app.core.cache import cache_delete_pattern

    await cache_delete_pattern("trending:*")
    return {"total_indexed": total, "languages": languages}


async def index_issues_task(ctx: dict) -> None:
    """Cron: index the languages users know first, then a base list."""
    async with AsyncSessionLocal() as db:
        try:
            result = await db.execute(
                text(
                    """
                    SELECT lang, COUNT(*) AS user_count
                    FROM (
                        SELECT jsonb_object_keys(skill_json->'languages') AS lang
                        FROM users
                        WHERE skill_json IS NOT NULL
                          AND jsonb_typeof(skill_json->'languages') = 'object'
                    ) sub
                    GROUP BY lang
                    ORDER BY user_count DESC
                    LIMIT 12
                    """
                )
            )
            user_languages = [row[0].lower() for row in result.fetchall()]
        except Exception as exc:
            logger.warning("Could not query user languages, using base list: %s", exc)
            user_languages = []

    languages = list(dict.fromkeys(user_languages + BASE_LANGUAGES))[:12]
    logger.info("Indexing %d languages: %s", len(languages), languages)
    await full_index(ctx, languages)


# ── Keeping stored issues current ─────────────────────────────────────────


async def sync_open_issues_task(ctx: dict, batch: int = SYNC_BATCH) -> Dict[str, int]:
    """Cron: refresh the least recently synced open issues from GitHub."""
    async with AsyncSessionLocal() as db:
        rows = (
            await db.execute(
                select(Issue, Repository.full_name)
                .join(Repository, Issue.repository_id == Repository.id)
                .where(Issue.state == "open")
                .order_by(Issue.last_synced_at.asc().nullsfirst())
                .limit(batch)
            )
        ).all()
        if not rows:
            return {"checked": 0, "closed": 0, "updated": 0}

        states = await github_service.fetch_issue_states([(fn, issue.number) for issue, fn in rows])
        now = datetime.now(timezone.utc)
        closed = updated = 0
        for issue, full_name in rows:
            key = (full_name, issue.number)
            if key not in states:
                continue  # lookup failed; retried next run
            state = states[key]
            issue.last_synced_at = now
            if state is None or state["state"] != "open":
                issue.state = "closed"
                closed += 1
                continue
            issue.comments = state["comments"]
            issue.labels = state["labels"]
            lowered = [lb.lower() for lb in state["labels"]]
            issue.is_good_first_issue = any("good first" in lb for lb in lowered)
            issue.is_help_wanted = any("help wanted" in lb for lb in lowered)
            issue.updated_at = parse_dt(state["updated_at"]) or issue.updated_at
            updated += 1
        await db.commit()
    logger.info("Issue sync: %d checked, %d updated, %d closed", len(rows), updated, closed)
    return {"checked": len(rows), "closed": closed, "updated": updated}


async def reembed_task(ctx: dict, batch: int = REEMBED_BATCH) -> Dict[str, int]:
    """Cron: fill in vectors that are missing or from another embedding model.

    Vectors from different models can't be compared, so after a model change
    (or a period when the embedding service failed) rows are re-embedded here
    rather than given a fallback vector from another space.
    """
    model = skill_service.current_embedding_model()
    issues_done = users_done = 0
    async with AsyncSessionLocal() as db:
        issues = (
            (
                await db.execute(
                    select(Issue)
                    .where(
                        Issue.state == "open",
                        or_(Issue.embedding_model.is_(None), Issue.embedding_model != model),
                    )
                    .limit(batch)
                )
            )
            .scalars()
            .all()
        )
        for issue in issues:
            vector, used = await skill_service.issue_text_to_vector(
                issue.title,
                issue.body,
                issue.labels,
                (issue.required_skills or {}).get("skills"),
            )
            if vector is not None:
                issue.skill_vector, issue.embedding_model = vector, used
                issues_done += 1

        users = (
            (
                await db.execute(
                    select(User)
                    .where(
                        User.skill_json.isnot(None),
                        or_(User.embedding_model.is_(None), User.embedding_model != model),
                    )
                    .limit(batch)
                )
            )
            .scalars()
            .all()
        )
        for user in users:
            vector, used = await skill_service.skill_fingerprint_to_vector(user.skill_json or {})
            if vector is not None:
                user.skill_vector, user.embedding_model = vector, used
                users_done += 1
        await db.commit()
    if issues_done or users_done:
        logger.info("Re-embedded %d issues and %d users with %s", issues_done, users_done, model)
    return {"issues": issues_done, "users": users_done}


async def cleanup_stale_issues_task(ctx: dict) -> None:
    """Cron: delete closed or long-inactive issues that nobody has saved.

    Saved issues are kept (and shown as closed) so users never lose them.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=STALE_AFTER_DAYS)
    async with AsyncSessionLocal() as db:
        try:
            saved = exists().where(SavedIssue.issue_id == Issue.id)
            stmt = (
                delete(Issue)
                .where(
                    and_(
                        or_(Issue.state != "open", Issue.updated_at < cutoff),
                        ~saved,
                    )
                )
                .returning(Issue.id)
            )
            result = await db.execute(stmt)
            deleted_count = len(result.fetchall())
            await db.commit()
            logger.info("Stale issue cleanup: removed %d issues", deleted_count)
        except Exception as exc:
            await db.rollback()
            logger.error("Stale issue cleanup failed: %s", exc)


def redis_settings_from_url(url: str) -> RedisSettings:
    """ARQ connection settings from REDIS_URL (redis://, rediss://, auth and db index).

    ARQ needs a RedisSettings instance; passing a dict crashes the worker at
    startup.
    """
    if not url or not url.startswith(("redis://", "rediss://", "unix://")):
        logger.warning("REDIS_URL is not a redis URL; ARQ will use localhost:6379")
        return RedisSettings()
    return RedisSettings.from_dsn(url)


class WorkerSettings:
    redis_settings = redis_settings_from_url(settings.REDIS_URL)
    functions = [
        full_index,
        index_language_issues,
        index_issues_task,
        store_issue_items,
        sync_open_issues_task,
        reembed_task,
        cleanup_stale_issues_task,
    ]
    on_startup = startup
    on_shutdown = shutdown
    keep_result = 3600
    keep_result_failed = 86400
    max_tries = 3
    job_timeout = 900
    cron_jobs = [
        cron(index_issues_task, hour={0, 6, 12, 18}, minute=0),
        cron(sync_open_issues_task, hour=set(range(1, 24, 2)), minute=15),
        cron(reembed_task, minute=45),
        cron(cleanup_stale_issues_task, hour=3, minute=30),
    ]


if __name__ == "__main__":
    from arq import run_worker

    asyncio.run(run_worker(WorkerSettings))  # type: ignore[arg-type]

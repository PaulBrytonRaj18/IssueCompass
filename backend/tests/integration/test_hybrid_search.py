"""Hybrid search on real PostgreSQL: full-text (tsvector/GIN) + pgvector + RRF."""

from datetime import datetime, timedelta, timezone

from app.core.database import AsyncSessionLocal
from app.models.models import Issue, Repository
from app.services import search_service, skill_service
from sqlalchemy import text

NOW = datetime.now(timezone.utc)


async def seed(rows):
    async with AsyncSessionLocal() as db:
        repo = Repository(
            github_id=1,
            full_name="acme/api",
            name="api",
            owner_login="acme",
            html_url="https://github.com/acme/api",
            stars=100,
            forks=1,
            primary_language="Python",
            pushed_at=NOW,
        )
        db.add(repo)
        await db.flush()
        for gid, title, body, days in rows:
            vec, model = await skill_service.issue_text_to_vector(title, body, [])
            db.add(
                Issue(
                    github_id=gid,
                    number=gid,
                    title=title,
                    body=body,
                    html_url=f"https://github.com/acme/api/issues/{gid}",
                    labels=[],
                    skill_vector=vec,
                    embedding_model=model,
                    repository_id=repo.id,
                    updated_at=NOW - timedelta(days=days),
                    required_skills={},
                )
            )
        await db.commit()


async def search(q, **kw):
    async with AsyncSessionLocal() as db:
        results, _ = await search_service.smart_search(db, q, None, **kw)
    return [r["issue"].github_id for r in results]


class TestHybridSearch:
    async def test_gin_index_exists_and_is_used(self):
        async with AsyncSessionLocal() as db:
            await db.execute(text("SET enable_seqscan = off"))
            plan = "\n".join(
                r[0]
                for r in await db.execute(
                    text(
                        "EXPLAIN SELECT id FROM issues "
                        "WHERE search_vector @@ websearch_to_tsquery('english', 'pagination')"
                    )
                )
            )
        assert "ix_issues_search_vector" in plan

    async def test_title_match_ranks_above_body_match(self):
        await seed(
            [
                (1, "Improve logging output", "Pagination of results is slow", 1),
                (2, "Add pagination to users endpoint", "Simple change", 1),
                (3, "Unrelated: fix typo in README", "docs only", 1),
            ]
        )
        from unittest.mock import AsyncMock, patch

        from app.services import github_service

        with patch.object(
            github_service, "search_issues_free_text", new=AsyncMock(return_value={"items": []})
        ):
            ids = await search("pagination", use_semantic=False)
        assert ids[:2] == [2, 1]
        assert 3 not in ids

    async def test_stemming_matches_word_forms(self):
        await seed([(1, "Paginate the search results", "", 1)])
        from unittest.mock import AsyncMock, patch

        from app.services import github_service

        with patch.object(
            github_service, "search_issues_free_text", new=AsyncMock(return_value={"items": []})
        ):
            ids = await search("pagination paginated", use_semantic=False)
        assert ids == [1]

    async def test_fusion_prefers_issues_found_by_both_rankings(self):
        await seed(
            [
                (1, "Add FastAPI pagination", "PostgreSQL query", 1),  # text + meaning
                (2, "Pagination for CLI output", "plain text", 1),  # text only
                (3, "FastAPI PostgreSQL connection pool", "", 1),  # meaning, words differ
            ]
        )
        from unittest.mock import AsyncMock, patch

        from app.services import github_service

        with patch.object(
            github_service, "search_issues_free_text", new=AsyncMock(return_value={"items": []})
        ):
            ids = await search("fastapi pagination")
        assert ids[0] == 1

    async def test_equally_relevant_results_most_recent_first(self):
        await seed([(1, "Old python issue", "", 50), (2, "New python issue", "", 1)])
        from unittest.mock import AsyncMock, patch

        from app.services import github_service

        with patch.object(
            github_service, "search_issues_free_text", new=AsyncMock(return_value={"items": []})
        ):
            ids = await search("python")
        assert ids[:2] == [2, 1]

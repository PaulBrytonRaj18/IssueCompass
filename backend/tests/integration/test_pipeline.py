"""End-to-end behaviour on a real PostgreSQL + pgvector database.

These cover what mocked tests cannot: SQL that only fails on Postgres (JSONB
functions, pgvector operators, ON CONFLICT), and the indexer -> sync ->
cleanup -> matching pipeline working together.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app import worker
from app.core import security
from app.core.database import AsyncSessionLocal
from app.models.models import Issue, Repository, SavedIssue, User
from app.services import github_service, skill_service
from sqlalchemy import func, select

NOW = datetime.now(timezone.utc)


def search_item(
    issue_id,
    repo="acme/api",
    title="Add pagination to FastAPI endpoint",
    labels=("good first issue",),
    days_old=1,
):
    ts = (NOW - timedelta(days=days_old)).isoformat()
    return {
        "id": issue_id,
        "number": issue_id % 10_000,
        "title": title,
        "body": "Uses PostgreSQL and SQLAlchemy.",
        "html_url": f"https://github.com/{repo}/issues/{issue_id % 10_000}",
        "repository_url": f"https://api.github.com/repos/{repo}",
        "labels": [{"name": n} for n in labels],
        "comments": 1,
        "state": "open",
        "user": {"login": "reporter"},
        "created_at": ts,
        "updated_at": ts,
    }


def repo_meta(full_name, github_id, language="Python", stars=1500, forks=120, pushed_days=2):
    owner, name = full_name.split("/")
    return {
        "github_id": github_id,
        "full_name": full_name,
        "name": name,
        "owner_login": owner,
        "description": f"{name} project",
        "html_url": f"https://github.com/{full_name}",
        "stars": stars,
        "forks": forks,
        "is_archived": False,
        "pushed_at": (NOW - timedelta(days=pushed_days)).isoformat(),
        "primary_language": language,
        "topics": ["api"],
    }


REPOS = {
    "acme/api": repo_meta("acme/api", 9001),
    "acme/engine": repo_meta("acme/engine", 9002, language="Rust", stars=40_000),
}


def fake_fetch_repositories():
    async def _fetch(names):
        return {n: REPOS[n] for n in names if n in REPOS}

    return patch.object(github_service, "fetch_repositories", new=AsyncMock(side_effect=_fetch))


async def count(model):
    async with AsyncSessionLocal() as db:
        return (await db.execute(select(func.count(model.id)))).scalar()


# ── Indexing ──────────────────────────────────────────────────────────────


class TestStoreIssueItems:
    async def test_stores_issues_with_real_repo_metadata_and_vectors(self):
        items = [
            search_item(1),
            search_item(2, repo="acme/engine", title="Fix borrow checker error in Rust parser"),
        ]
        with fake_fetch_repositories():
            summary = await worker.store_issue_items({}, items)
        assert summary["stored"] == 2

        async with AsyncSessionLocal() as db:
            repo = (
                await db.execute(select(Repository).where(Repository.full_name == "acme/api"))
            ).scalar_one()
            issue = (await db.execute(select(Issue).where(Issue.github_id == 1))).scalar_one()
        assert repo.github_id == 9001  # real GitHub id, not a hash of the name
        assert repo.stars == 1500 and repo.forks == 120 and repo.pushed_at is not None
        assert issue.embedding_model == skill_service.current_embedding_model()
        assert issue.skill_vector is not None and len(issue.skill_vector) == 128
        assert "fastapi" in issue.required_skills["skills"]
        assert issue.last_synced_at is not None

    async def test_second_run_refreshes_instead_of_duplicating(self):
        with fake_fetch_repositories():
            await worker.store_issue_items({}, [search_item(1)])
            updated = search_item(1)
            updated["comments"] = 9
            summary = await worker.store_issue_items({}, [updated])
        assert summary == {"stored": 0, "refreshed": 1, "skipped": 0}
        async with AsyncSessionLocal() as db:
            issue = (await db.execute(select(Issue).where(Issue.github_id == 1))).scalar_one()
        assert issue.comments == 9
        assert await count(Issue) == 1

    async def test_issue_skipped_when_repo_metadata_unavailable(self):
        with fake_fetch_repositories():
            summary = await worker.store_issue_items({}, [search_item(3, repo="ghost/missing")])
        assert summary["skipped"] == 1
        assert await count(Issue) == 0

    async def test_index_language_issues_end_to_end(self):
        payload = {"items": [search_item(10), search_item(11)]}
        with (
            fake_fetch_repositories(),
            patch.object(
                github_service, "search_issues_global", new=AsyncMock(return_value=payload)
            ),
        ):
            result = await worker.index_language_issues({}, "python", "good first issue")
        assert result["indexed"] == 2 and "error" not in result


class TestIndexLanguagePriority:
    async def test_user_languages_query_runs_on_jsonb(self):
        """jsonb_object_keys failed on the old JSON columns and was silently skipped."""
        async with AsyncSessionLocal() as db:
            db.add(
                User(github_id=1, github_username="zig-fan", skill_json={"languages": {"zig": 1.0}})
            )
            await db.commit()
        full_index = AsyncMock(return_value={})
        with patch.object(worker, "full_index", new=full_index):
            await worker.index_issues_task({})
        languages = full_index.call_args.args[1]
        assert languages[0] == "zig"


# ── Keeping issues current ────────────────────────────────────────────────


class TestSyncAndCleanup:
    async def _seed(self):
        with fake_fetch_repositories():
            await worker.store_issue_items(
                {}, [search_item(1), search_item(2), search_item(3), search_item(4, days_old=60)]
            )

    async def test_sync_marks_closed_and_updates_open(self):
        await self._seed()
        states = {
            ("acme/api", 1): {
                "state": "closed",
                "comments": 3,
                "updated_at": NOW.isoformat(),
                "labels": [],
            },
            ("acme/api", 2): {
                "state": "open",
                "comments": 7,
                "updated_at": NOW.isoformat(),
                "labels": ["help wanted"],
            },
            ("acme/api", 3): None,  # deleted on GitHub
            # issue 4 lookup failed -> absent -> left untouched
        }
        with patch.object(github_service, "fetch_issue_states", new=AsyncMock(return_value=states)):
            result = await worker.sync_open_issues_task({})
        assert result == {"checked": 4, "closed": 2, "updated": 1}
        async with AsyncSessionLocal() as db:
            by_id = {i.github_id: i for i in (await db.execute(select(Issue))).scalars()}
        assert by_id[1].state == "closed" and by_id[3].state == "closed"
        assert (
            by_id[2].comments == 7 and by_id[2].is_help_wanted and not by_id[2].is_good_first_issue
        )
        assert by_id[4].state == "open" and by_id[4].last_synced_at is not None

    async def test_cleanup_never_deletes_saved_issues(self):
        await self._seed()
        async with AsyncSessionLocal() as db:
            user = User(github_id=5, github_username="saver")
            db.add(user)
            await db.flush()
            issues = {i.github_id: i for i in (await db.execute(select(Issue))).scalars()}
            issues[1].state = "closed"
            issues[2].state = "closed"
            db.add(SavedIssue(user_id=user.id, issue_id=issues[2].id))
            await db.commit()

        await worker.cleanup_stale_issues_task({})

        async with AsyncSessionLocal() as db:
            remaining = {i.github_id for i in (await db.execute(select(Issue))).scalars()}
        # 1: closed, unsaved -> deleted. 2: closed but saved -> kept.
        # 3: fresh and open -> kept. 4: 60 days inactive, unsaved -> deleted.
        assert remaining == {2, 3}


class TestReembed:
    async def test_missing_and_foreign_vectors_are_recomputed(self):
        with fake_fetch_repositories():
            await worker.store_issue_items({}, [search_item(1), search_item(2)])
        async with AsyncSessionLocal() as db:
            issues = (await db.execute(select(Issue).order_by(Issue.github_id))).scalars().all()
            issues[0].skill_vector, issues[0].embedding_model = None, None
            issues[1].embedding_model = "some-old-model:128"
            db.add(
                User(github_id=7, github_username="u", skill_json={"languages": {"python": 1.0}})
            )
            await db.commit()

        result = await worker.reembed_task({})

        assert result == {"issues": 2, "users": 1}
        model = skill_service.current_embedding_model()
        async with AsyncSessionLocal() as db:
            models = {i.embedding_model for i in (await db.execute(select(Issue))).scalars()}
            user = (await db.execute(select(User))).scalar_one()
        assert models == {model}
        assert user.embedding_model == model and user.skill_vector is not None


# ── API on real data ──────────────────────────────────────────────────────


@pytest.fixture
def api():
    from fastapi.testclient import TestClient
    from main import app

    with TestClient(app) as client:
        yield client


async def seed_user_and_issues():
    with fake_fetch_repositories():
        await worker.store_issue_items(
            {},
            [
                search_item(1, title="Add pagination to the FastAPI users endpoint"),
                search_item(2, title="Document SQLAlchemy session handling in FastAPI"),
                search_item(
                    3,
                    repo="acme/engine",
                    title="Fix borrow checker error in Rust parser",
                    labels=(),
                ),
            ],
        )
    fp = {
        "languages": {"python": 0.9, "javascript": 0.1},
        "topics": ["fastapi"],
        "top_skills": ["python", "fastapi", "postgresql"],
        "categories": {"backend": ["python", "fastapi"]},
        "experience_level": "beginner",
        "total_repos": 3,
        "total_stars_received": 0,
    }
    vector, model = await skill_service.skill_fingerprint_to_vector(fp)
    async with AsyncSessionLocal() as db:
        user = User(
            github_id=42,
            github_username="pydev",
            skill_json=fp,
            skill_vector=vector,
            embedding_model=model,
        )
        db.add(user)
        await db.commit()
        return user.id


async def auth_headers(user_id: int) -> dict:
    """Bearer header for a real, active session."""
    async with AsyncSessionLocal() as db:
        tokens = await security.start_session(db, user_id)
        await db.commit()
    return {"Authorization": f"Bearer {tokens.access_token}"}


class TestMatchesEndpoint:
    async def test_ranks_by_fit_using_pgvector_candidates(self, api):
        uid = await seed_user_and_issues()
        headers = await auth_headers(uid)
        with patch.object(
            github_service, "fetch_live_issues_for_user", new=AsyncMock(return_value=[])
        ):
            resp = api.get("/api/v1/issues/matches", headers=headers)
        assert resp.status_code == 200, resp.text
        matches = resp.json()["matches"]
        assert [m["issue"]["github_id"] for m in matches][:2] in ([1, 2], [2, 1])
        rust = next(m for m in matches if m["issue"]["github_id"] == 3)
        assert rust["match_score"] < matches[0]["match_score"]
        top_repo = matches[0]["issue"]["repository"]
        assert top_repo["stars"] == 1500  # real metadata reaches the response

    async def test_language_filter_on_real_rows(self, api):
        uid = await seed_user_and_issues()
        headers = await auth_headers(uid)
        with patch.object(
            github_service, "fetch_live_issues_for_user", new=AsyncMock(return_value=[])
        ):
            resp = api.get("/api/v1/issues/matches", headers=headers, params={"language": "Rust"})
        assert {m["issue"]["github_id"] for m in resp.json()["matches"]} == {3}

    async def test_live_results_rank_alongside_indexed_ones(self, api):
        """Live results used to get similarity 0 in a second ranking pass and sank."""
        uid = await seed_user_and_issues()
        live = search_item(500, repo="acme/api", title="FastAPI: add PostgreSQL health check")
        live["_repo"] = github_service.repo_stub_from_issue(live, language="python")
        headers = await auth_headers(uid)
        with (
            patch.object(
                github_service, "fetch_live_issues_for_user", new=AsyncMock(return_value=[live])
            ),
            patch("app.core.queue.enqueue", new=AsyncMock(return_value="job")),
        ):
            resp = api.get("/api/v1/issues/matches", headers=headers)
        matches = resp.json()["matches"]
        position = [m["issue"]["github_id"] for m in matches].index(500)
        assert position <= 2
        live_match = matches[position]
        # Enriched from the stored repository row.
        assert live_match["issue"]["repository"]["stars"] == 1500


class TestSearchEndpoint:
    async def test_signed_in_search_on_real_rows(self, api):
        uid = await seed_user_and_issues()
        headers = await auth_headers(uid)
        with patch.object(
            github_service, "search_issues_free_text", new=AsyncMock(return_value={"items": []})
        ):
            resp = api.get(
                "/api/v1/issues/smart-search", params={"q": "fastapi pagination"}, headers=headers
            )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["personalized"] is True
        assert body["matches"][0]["issue"]["github_id"] == 1

    async def test_saved_issue_survives_cleanup_and_is_listed(self, api):
        uid = await seed_user_and_issues()
        headers = await auth_headers(uid)
        assert api.post("/api/v1/issues/save/1", headers=headers).status_code == 200
        async with AsyncSessionLocal() as db:
            issue = (await db.execute(select(Issue).where(Issue.id == 1))).scalar_one()
            issue.state = "closed"
            await db.commit()
        await worker.cleanup_stale_issues_task({})
        saved = api.get("/api/v1/issues/saved", headers=headers).json()
        assert [i["id"] for i in saved] == [1]
        assert saved[0]["state"] == "closed"

"""Embedding spaces are never mixed (Jina vectors vs hash vectors)."""

from unittest.mock import AsyncMock, MagicMock, patch

from app.services import ai_service, skill_service


class TestEmbeddingPolicy:
    async def test_jina_failure_returns_no_vector_instead_of_hash(self):
        with (
            patch.object(ai_service, "EMBEDDINGS_ENABLED", True),
            patch.object(ai_service, "generate_embedding", new=AsyncMock(return_value=None)),
        ):
            assert await skill_service.issue_text_to_vector("t", "b", []) == (None, None)
            fp = {"languages": {"python": 1.0}, "top_skills": ["python"]}
            assert await skill_service.skill_fingerprint_to_vector(fp) == (None, None)

    async def test_jina_success_records_model_and_task(self):
        embed = AsyncMock(return_value=[0.1] * 128)
        with (
            patch.object(ai_service, "EMBEDDINGS_ENABLED", True),
            patch.object(ai_service, "generate_embedding", new=embed),
        ):
            vec, model = await skill_service.issue_text_to_vector("Fix parser", "", [])
            _, user_model = await skill_service.skill_fingerprint_to_vector(
                {"languages": {"python": 1.0}}
            )
        assert len(vec) == 128 and model == user_model
        assert model.startswith("jina-embeddings-v3:")
        tasks = [c.kwargs["task"] for c in embed.call_args_list]
        assert tasks == [skill_service.TASK_PASSAGE, skill_service.TASK_QUERY]

    async def test_hash_mode_when_embeddings_disabled(self):
        with patch.object(ai_service, "EMBEDDINGS_ENABLED", False):
            vec, model = await skill_service.issue_text_to_vector("Fix FastAPI bug", "", [])
        assert model == skill_service.HASH_MODEL and len(vec) == 128

    async def test_task_is_sent_to_jina(self):
        resp = MagicMock(status_code=200, headers={})
        resp.raise_for_status = MagicMock()
        resp.json = MagicMock(return_value={"data": [{"embedding": [0.0] * 128}]})
        client = MagicMock()
        client.post = AsyncMock(return_value=resp)
        with (
            patch.object(ai_service, "EMBEDDINGS_ENABLED", True),
            patch.object(ai_service, "_get_client", new=AsyncMock(return_value=client)),
        ):
            await ai_service._call_jina_embed("hello", task="retrieval.query")
        assert client.post.call_args.kwargs["json"]["task"] == "retrieval.query"

    async def test_wrong_dimension_vector_is_discarded(self):
        with (
            patch.object(ai_service, "EMBEDDINGS_ENABLED", True),
            patch.object(ai_service, "_call_jina_embed", new=AsyncMock(return_value=[0.1] * 64)),
        ):
            assert await ai_service.generate_embedding("text", task="retrieval.passage") is None

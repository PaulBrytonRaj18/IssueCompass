"""Ranking quality must not regress on the hand-labelled evaluation set (eval/)."""

import pytest
from eval import ranking


async def test_production_ranking_quality_floor():
    cases = await ranking.build()
    result = ranking.evaluate(cases, ranking.production_scorer, seed=0)
    assert result["ndcg@10"] >= 0.95, result
    assert result["mrr"] >= 0.95, result
    assert min(result["per_case"].values()) >= 0.9, result["per_case"]


async def test_production_beats_every_single_factor_baseline():
    cases = await ranking.build()
    production = ranking.evaluate(cases, ranking.production_scorer, seed=0)["ndcg@10"]
    for factor in ("skill_overlap", "popularity", "freshness"):
        baseline = ranking.evaluate(cases, ranking.factor_scorer(factor), seed=0)["ndcg@10"]
        assert production > baseline + 0.03, (factor, production, baseline)


def test_metrics():
    assert ranking.ndcg([3, 2, 1, 0]) == 1.0
    assert ranking.ndcg([0, 1, 2, 3]) < 0.7
    assert ranking.mrr([0, 1, 3]) == pytest.approx(1 / 3)
    assert ranking.precision_at([3, 3, 0, 0, 2], 5) == 0.6

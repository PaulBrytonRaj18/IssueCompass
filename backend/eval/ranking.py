"""Offline ranking evaluation for scoring_service.

Scores every hand-labelled (profile, issue) pair in ``ranking_set.json`` with
the production scoring code, ranks each profile's issues, and reports
NDCG@10, MRR and precision@5 against the human grades — next to simple
baselines, so a change to weights or factors can be judged by numbers.

    python -m eval.ranking                       # current weights
    python -m eval.ranking --weights semantic=0.2,skill_overlap=0.35
    python -m eval.ranking --search 300          # random search over weights

Run from backend/. Uses hash vectors (no embedding API needed), so the
semantic factor here reflects the hash model, not Jina.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional
from unittest.mock import patch

os.environ.setdefault("EMBEDDINGS_ENABLED", "false")
os.environ.setdefault("AI_ENABLED", "false")
os.environ.setdefault("SECRET_KEY", "eval-only-secret-key-0123456789abcdef")
os.environ.setdefault("GITHUB_TOKEN", "eval")

DATA = Path(__file__).with_name("ranking_set.json")
RELEVANT = 2  # grade >= 2 counts as a relevant result for MRR / precision


def dcg(grades: List[int], k: int) -> float:
    return sum((2**g - 1) / math.log2(i + 2) for i, g in enumerate(grades[:k]))


def ndcg(ranked: List[int], k: int = 10) -> float:
    ideal = dcg(sorted(ranked, reverse=True), k)
    return dcg(ranked, k) / ideal if ideal else 0.0


def mrr(ranked: List[int]) -> float:
    return next((1.0 / (i + 1) for i, g in enumerate(ranked) if g >= RELEVANT), 0.0)


def precision_at(ranked: List[int], k: int = 5) -> float:
    return sum(1 for g in ranked[:k] if g >= RELEVANT) / k


def load_cases() -> List[dict]:
    return json.loads(DATA.read_text())["cases"]


async def materialise(case: dict) -> tuple[dict, list]:
    """Profile + (issue, repo, grade) dicts with vectors and real datetimes."""
    from app.services import skill_service

    now = datetime.now(timezone.utc)
    profile = dict(case["profile"])
    profile.setdefault("categories", {})
    uvec, umodel = await skill_service.skill_fingerprint_to_vector(profile)
    profile["_vector"], profile["_model"] = uvec, umodel
    items = []
    for raw in case["issues"]:
        vec, model = await skill_service.issue_text_to_vector(
            raw["title"], raw["body"], raw["labels"], raw["required_skills"].get("skills")
        )
        issue = {
            "id": raw["id"],
            "title": raw["title"],
            "body": raw["body"],
            "labels": raw["labels"],
            "is_good_first_issue": "good first issue" in raw["labels"],
            "required_skills": raw["required_skills"],
            "updated_at": now - timedelta(days=raw["updated_days"]),
            "skill_vector": vec,
            "embedding_model": model,
        }
        r = raw["repo"]
        repo = {
            "primary_language": r["primary_language"],
            "stars": r["stars"],
            "forks": r["forks"],
            "pushed_at": now - timedelta(days=r["pushed_days"]),
            "is_archived": r["archived"],
        }
        items.append((issue, repo, raw["grade"]))
    return profile, items


Scorer = Callable[[dict, dict, dict], float]


def production_scorer(profile: dict, issue: dict, repo: dict) -> float:
    from app.services import scoring_service

    return scoring_service.score_issue(
        profile, issue, repo, profile["_vector"], profile["_model"]
    ).total


def factor_scorer(name: str) -> Scorer:
    def score(profile, issue, repo):
        from app.services import scoring_service

        f = scoring_service.score_issue(
            profile, issue, repo, profile["_vector"], profile["_model"]
        ).factors
        return f.get(name) or 0.0

    return score


def evaluate(materialised: list, scorer: Scorer, seed: Optional[int] = None) -> Dict[str, float]:
    rng = random.Random(seed)
    per_case = {}
    for case_id, (profile, items) in materialised:
        scored = [
            (scorer(profile, issue, repo), rng.random(), grade) for issue, repo, grade in items
        ]
        ranked = [grade for _, _, grade in sorted(scored, key=lambda t: (-t[0], t[1]))]
        per_case[case_id] = (ndcg(ranked), mrr(ranked), precision_at(ranked))
    n = len(per_case)
    return {
        "ndcg@10": sum(v[0] for v in per_case.values()) / n,
        "mrr": sum(v[1] for v in per_case.values()) / n,
        "p@5": sum(v[2] for v in per_case.values()) / n,
        "per_case": {k: round(v[0], 3) for k, v in per_case.items()},
    }


def random_baseline(materialised: list, runs: int = 50) -> Dict[str, float]:
    totals = {"ndcg@10": 0.0, "mrr": 0.0, "p@5": 0.0}
    for seed in range(runs):
        result = evaluate(materialised, lambda *_: 0.0, seed=seed)
        for k in totals:
            totals[k] += result[k] / runs
    return totals


async def build() -> list:
    return [(c["id"], await materialise(c)) for c in load_cases()]


def _weights_patch(weights: Dict[str, float]):
    from app.core.config import get_settings

    s = get_settings()
    return patch.multiple(s, **{f"SCORE_WEIGHT_{k.upper()}": v for k, v in weights.items()})


def report(materialised: list) -> Dict[str, Dict[str, float]]:
    rows = {
        "production scoring": evaluate(materialised, production_scorer, seed=0),
        "baseline: random order": random_baseline(materialised),
        "baseline: freshness only": evaluate(materialised, factor_scorer("freshness"), seed=0),
        "baseline: popularity only": evaluate(materialised, factor_scorer("popularity"), seed=0),
        "baseline: skill overlap only": evaluate(
            materialised, factor_scorer("skill_overlap"), seed=0
        ),
    }
    print(f"{'ranking':32} {'NDCG@10':>8} {'MRR':>6} {'P@5':>6}")
    for name, m in rows.items():
        print(f"{name:32} {m['ndcg@10']:8.3f} {m['mrr']:6.3f} {m['p@5']:6.3f}")
    print("\nper profile (production NDCG@10):")
    for case_id, value in rows["production scoring"]["per_case"].items():
        print(f"  {case_id:28} {value:.3f}")
    return rows


def search(materialised: list, trials: int, seed: int = 7) -> None:
    from app.services import scoring_service

    rng = random.Random(seed)
    best = (evaluate(materialised, production_scorer, seed=0)["ndcg@10"], scoring_service.weights())
    print(f"current weights NDCG@10 = {best[0]:.3f}")
    for _ in range(trials):
        raw = {k: rng.random() for k in scoring_service.FACTORS}
        total = sum(raw.values())
        candidate = {k: round(v / total, 3) for k, v in raw.items()}
        with _weights_patch(candidate):
            value = evaluate(materialised, production_scorer, seed=0)["ndcg@10"]
        if value > best[0]:
            best = (value, candidate)
    print(f"best of {trials} random weightings NDCG@10 = {best[0]:.3f}: {best[1]}")
    print("Note: 56 labelled issues is a small set; treat gains under ~0.02 as noise.")


def main(argv: Optional[List[str]] = None) -> int:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--weights", help="override weights, e.g. semantic=0.2,freshness=0.1")
    parser.add_argument("--search", type=int, metavar="N", help="random search over N weightings")
    args = parser.parse_args(argv)

    materialised = asyncio.run(build())
    if args.weights:
        overrides = {k: float(v) for k, v in (p.split("=") for p in args.weights.split(","))}
        with _weights_patch(overrides):
            report(materialised)
    else:
        report(materialised)
    if args.search:
        print()
        search(materialised, args.search)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Natural-language issue search.

A query is parsed into a ``SearchIntent`` (LLM when enabled, else the shared
taxonomy), matched against indexed issues, topped up from GitHub search when
the database has too few results, and ranked:

    relevance = keyword match, blended with semantic similarity when the
                query and the issue were embedded with the same model
    final     = relevance                         (anonymous)
              = 0.5 * relevance + 0.5 * fit       (signed in; fit is
                scoring_service.score_issue, computed once)
"""

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import parse_dt
from app.models.models import Issue, Repository, User
from app.services import ai_service, scoring_service, skill_service, taxonomy

logger = logging.getLogger(__name__)

DIFFICULTY_TERMS = {
    "beginner": [
        "beginner",
        "easy",
        "simple",
        "starter",
        "first",
        "good first",
        "good-first",
        "junior",
        "entry",
        "low hanging",
        "trivial",
        "newcomer",
        "newcomers",
        "novice",
        "basic",
        "introductory",
    ],
    "intermediate": ["intermediate", "medium", "moderate", "standard", "normal"],
    "advanced": [
        "advanced",
        "complex",
        "difficult",
        "expert",
        "hard",
        "challenging",
        "deep",
        "core",
        "major",
        "senior",
    ],
}

LABEL_TERMS = {
    "good_first": ["good first issue", "good-first", "good first", "beginner friendly", "starter"],
    "help_wanted": ["help wanted", "help-wanted"],
}

PERSONAL_WEIGHT = 0.5
SEMANTIC_WEIGHT = 0.4

_STOP_WORDS = {
    "the",
    "and",
    "for",
    "with",
    "that",
    "this",
    "issue",
    "issues",
    "want",
    "looking",
    "find",
    "some",
    "any",
    "can",
    "into",
    "from",
    "tasks",
    "task",
    "work",
    "projects",
    "project",
    "help",
    "wanted",
    "good",
    "first",
    "level",
    "development",
    "stack",
    "full",
}


@dataclass
class SearchIntent:
    keywords: List[str] = field(default_factory=list)
    # Programming languages (canonical taxonomy names); used to filter repos.
    languages: List[str] = field(default_factory=list)
    # Every technology mentioned, languages included.
    skills: List[str] = field(default_factory=list)
    difficulty: Optional[str] = None
    labels: List[str] = field(default_factory=list)
    topics: List[str] = field(default_factory=list)
    categories: List[str] = field(default_factory=list)
    raw_query: str = ""

    @property
    def is_empty(self) -> bool:
        return not any(
            [
                self.keywords,
                self.languages,
                self.skills,
                self.difficulty,
                self.labels,
                self.topics,
                self.categories,
            ]
        )


def _contains_phrase(text: str, phrase: str) -> bool:
    return re.search(rf"(?<![\w-]){re.escape(phrase)}(?![\w-])", text) is not None


def _apply_skills(intent: SearchIntent, skills: List[str]) -> None:
    for name in skills:
        if name not in intent.skills:
            intent.skills.append(name)
    for lang in taxonomy.languages_for(intent.skills):
        if lang not in intent.languages:
            intent.languages.append(lang)
    for cat in taxonomy.categories_for(intent.skills):
        if cat not in intent.categories:
            intent.categories.append(cat)


async def parse_natural_query(query: str) -> SearchIntent:
    query_lower = query.lower().strip()
    intent = SearchIntent(raw_query=query)
    if not query_lower:
        return intent

    if ai_service.AI_ENABLED:
        try:
            ai = await ai_service.parse_query_with_ai(query)
        except Exception as exc:
            logger.warning("AI query parsing failed, using taxonomy: %s", exc)
            ai = None
        if ai:
            terms = [
                t
                for t in (ai.get("languages") or []) + (ai.get("keywords") or [])
                if isinstance(t, str)
            ]
            _apply_skills(intent, sorted({c for c in (taxonomy.canonical(t) for t in terms) if c}))
            if ai.get("difficulty") in DIFFICULTY_TERMS:
                intent.difficulty = ai["difficulty"]
            for label in ai.get("labels") or []:
                low = str(label).lower()
                if "first" in low and "good_first" not in intent.labels:
                    intent.labels.append("good_first")
                elif "help" in low and "help_wanted" not in intent.labels:
                    intent.labels.append("help_wanted")
            for cat in ai.get("categories") or []:
                if cat in taxonomy.CATEGORIES and cat not in intent.categories:
                    intent.categories.append(cat)
            intent.keywords = [
                k.lower()
                for k in (ai.get("keywords") or [])
                if isinstance(k, str) and not taxonomy.canonical(k)
            ][:10]
            return intent

    for level, terms in DIFFICULTY_TERMS.items():
        if any(_contains_phrase(query_lower, t) for t in terms):
            intent.difficulty = level
            break

    for canon, terms in LABEL_TERMS.items():
        if any(_contains_phrase(query_lower, t) for t in terms):
            intent.labels.append(canon)

    # People type technology words into a search box, so "go" counts here.
    skills = taxonomy.extract_skills(query_lower, allow_ambiguous=True)
    _apply_skills(intent, skills)

    consumed = set()
    for name in skills:
        skill = taxonomy.get(name)
        if skill:
            for alias in (skill.name, *skill.aliases, *skill.ambiguous):
                consumed.update(taxonomy.tokenize(alias))
    for terms in list(DIFFICULTY_TERMS.values()) + list(LABEL_TERMS.values()):
        for t in terms:
            consumed.update(taxonomy.tokenize(t))

    words = re.findall(r"\b[a-z][a-z0-9+#.-]{2,}\b", query_lower)
    intent.keywords = [w for w in words if w not in consumed and w not in _STOP_WORDS][:10]
    return intent


def expand_query(intent: SearchIntent) -> str:
    terms = list(intent.keywords)
    for skill in intent.skills:
        if skill not in terms:
            terms.append(skill)
    if intent.difficulty:
        terms.insert(0, intent.difficulty)
    return " ".join(terms)


async def smart_search(
    db: AsyncSession,
    query: str,
    user: Optional[User] = None,
    language_filter: Optional[str] = None,
    label_filter: Optional[str] = None,
    difficulty: Optional[str] = None,
    limit: int = 30,
    offset: int = 0,
    use_semantic: bool = True,
) -> tuple[List[Dict[str, Any]], SearchIntent]:
    intent = await parse_natural_query(query)

    if language_filter:
        lang = taxonomy.canonical(language_filter) or language_filter.lower()
        intent.languages = [lang]
    if label_filter and label_filter not in intent.labels:
        intent.labels.append(label_filter)
    if difficulty:
        intent.difficulty = difficulty

    results = await _db_search(db=db, intent=intent, limit=max(limit + offset, 50))
    if len(results) < limit + offset:
        results.extend(await _github_fallback(query, intent))

    if use_semantic and results:
        await _apply_semantic_relevance(results, intent)

    for r in results:
        r["relevance"] = r["match_score"]
        if user is not None and user.skill_json:
            fit = scoring_service.score_issue(
                user.skill_json,
                r["issue"],
                r["repository"],
                user.skill_vector,
                user.embedding_model,
            )
            r["match_score"] = round(
                (1 - PERSONAL_WEIGHT) * r["relevance"] + PERSONAL_WEIGHT * fit.total, 4
            )
            r["matching_skills"] = fit.matched_skills
            r["why_matched"] = f"{r['why_matched']}; {fit.explanation}"

    results.sort(key=lambda x: x["match_score"], reverse=True)
    return results[offset : offset + limit], intent


def _language_condition(intent: SearchIntent):
    names = [taxonomy.github_language(lang) or lang for lang in intent.languages]
    return or_(*[Repository.primary_language.ilike(n) for n in names])


async def _db_search(
    db: AsyncSession, intent: SearchIntent, limit: int = 100
) -> List[Dict[str, Any]]:
    conditions = [Issue.state == "open"]

    if intent.languages:
        conditions.append(_language_condition(intent))

    if intent.difficulty == "beginner":
        conditions.append(or_(Issue.complexity_score < 0.35, Issue.is_good_first_issue.is_(True)))
    elif intent.difficulty == "advanced":
        conditions.append(Issue.complexity_score > 0.65)

    if "good_first" in intent.labels:
        conditions.append(Issue.is_good_first_issue.is_(True))
    if "help_wanted" in intent.labels:
        conditions.append(Issue.is_help_wanted.is_(True))

    # Non-language skills and keywords must appear in the title or body.
    text_terms = [s for s in intent.skills if not taxonomy.is_language(s)] + intent.keywords
    keyword_conditions = [
        or_(Issue.title.ilike(f"%{kw}%"), Issue.body.ilike(f"%{kw}%")) for kw in text_terms
    ]
    if keyword_conditions:
        conditions.append(or_(*keyword_conditions))

    stmt = (
        select(Issue, Repository)
        .join(Repository, Issue.repository_id == Repository.id)
        .where(and_(*conditions))
        .order_by(Issue.updated_at.desc().nullslast())
        .limit(limit)
    )
    rows = (await db.execute(stmt)).fetchall()

    scored = []
    for issue, repo in rows:
        relevance = _keyword_relevance_score(issue, intent)
        scored.append(
            {
                "issue": issue,
                "repository": repo,
                "match_score": round(relevance, 4),
                "matching_skills": sorted(scoring_service.issue_skills(issue) & set(intent.skills))[
                    :5
                ],
                "why_matched": _generate_why(intent),
            }
        )
    return scored


async def _github_fallback(
    query: str, intent: SearchIntent, per_page: int = 30
) -> List[Dict[str, Any]]:
    from app.services import github_service

    q = (
        " ".join(intent.keywords + [s for s in intent.skills if not taxonomy.is_language(s)])
        or query
    )
    language = intent.languages[0] if intent.languages else None
    if language:
        q = f"{q} {taxonomy.search_qualifier(language)}"
    if "good_first" in intent.labels:
        q += ' label:"good first issue"'
    if "help_wanted" in intent.labels:
        q += ' label:"help wanted"'

    try:
        results = await github_service.search_issues_free_text(query=q, per_page=per_page)
    except Exception as exc:
        logger.warning("GitHub fallback search failed: %s", exc)
        return []

    parsed = []
    for item in results.get("items", []):
        if item.get("pull_request"):
            continue
        repo_data = github_service.repo_stub_from_issue(
            item, language=taxonomy.github_language(language) if language else None
        )
        full_name = repo_data.get("full_name", "")
        labels = [lb["name"] for lb in item.get("labels", [])]
        lowered = [lb.lower() for lb in labels]
        issue = Issue(
            id=None,
            github_id=item["id"],
            number=item["number"],
            title=item.get("title", ""),
            body=(item.get("body") or "")[:2000],
            html_url=item["html_url"],
            state="open",
            labels=labels,
            is_good_first_issue=any("good first" in lb for lb in lowered),
            is_help_wanted=any("help wanted" in lb for lb in lowered),
            comments=item.get("comments") or 0,
            created_at=parse_dt(item.get("created_at")),
            updated_at=parse_dt(item.get("updated_at")),
            complexity_score=0.5,
            repository_id=None,
        )
        repo = Repository(
            id=None,
            full_name=full_name,
            name=repo_data.get("name", ""),
            owner_login=full_name.split("/")[0] if full_name else "",
            html_url=repo_data.get("html_url", ""),
            # Search results carry no repository metadata: leave it unknown
            # (None) so scoring doesn't treat it as zero stars.
            stars=None,
            forks=None,
            is_archived=False,
            last_indexed=None,
            primary_language=repo_data.get("language"),
            description=repo_data.get("description"),
        )
        relevance = _keyword_relevance_score(issue, intent)
        parsed.append(
            {
                "issue": issue,
                "repository": repo,
                "match_score": round(max(relevance, 0.3), 4),
                "matching_skills": [],
                "why_matched": f"GitHub result for: {intent.raw_query or query}",
            }
        )
    return parsed


def _keyword_relevance_score(issue: Issue, intent: SearchIntent) -> float:
    text = f"{issue.title or ''} {issue.body or ''} {' '.join(issue.labels or [])}".lower()
    issue_skill_names = set(taxonomy.extract_skills(text, allow_ambiguous=True))

    score = 0.0
    total = 0.0
    for kw in intent.keywords:
        total += 1.0
        if _contains_phrase(text, kw):
            score += 1.0
    for skill in intent.skills:
        total += 1.5
        if skill in issue_skill_names:
            score += 1.5
    if intent.difficulty:
        total += 0.5
        if _contains_phrase(text, intent.difficulty):
            score += 0.5
    return score / total if total > 0 else 0.3


async def _apply_semantic_relevance(results: List[Dict[str, Any]], intent: SearchIntent) -> None:
    query_vector, query_model = await skill_service.query_to_vector(
        expand_query(intent) or intent.raw_query
    )
    if query_vector is None:
        return
    for r in results:
        issue = r["issue"]
        sim = scoring_service.semantic_factor(
            query_vector,
            query_model,
            getattr(issue, "skill_vector", None),
            getattr(issue, "embedding_model", None),
        )
        if sim is None:
            continue
        r["match_score"] = round(
            (1 - SEMANTIC_WEIGHT) * r["match_score"] + SEMANTIC_WEIGHT * sim, 4
        )


def _generate_why(intent: SearchIntent) -> str:
    parts = []
    if intent.skills:
        parts.append(f"matches {', '.join(intent.skills[:3])}")
    if intent.difficulty:
        parts.append(f"{intent.difficulty} level")
    if intent.labels:
        parts.append(intent.labels[0].replace("_", " "))
    if intent.keywords:
        parts.append(f"keyword: {', '.join(intent.keywords[:3])}")
    return "Found: " + ", ".join(parts) if parts else "Matched your search query"

"""Canonical skill taxonomy — the single source of truth for skill names.

Replaces the three separate keyword tables that used to live in
skill_service, search_service and scoring. Matching is by whole tokens and
phrases, never substrings, so "javascript" is not "java", "django" is not
"go", and every word containing a "c" is not a systems skill.

Two ways in:
  * ``canonical(term)`` for structured values (GitHub repo language, topics,
    labels, skill lists returned by the LLM). Every alias is accepted.
  * ``extract_skills(text)`` for free text (issue titles and bodies). Aliases
    that are ordinary English words or single letters ("go", "c", "r",
    "express", "spring") are skipped unless ``allow_ambiguous=True``, which
    the search box uses because users type technology words there.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Set, Tuple

CATEGORIES = ("frontend", "backend", "database", "devops", "ai_ml", "mobile", "systems")


@dataclass(frozen=True)
class Skill:
    name: str
    categories: Tuple[str, ...]
    aliases: Tuple[str, ...] = ()
    # Aliases that are only trusted in structured fields or search queries.
    ambiguous: Tuple[str, ...] = ()
    # Set for programming languages: the name GitHub uses for repo languages.
    github_language: Optional[str] = None
    # Frameworks imply their language (django -> python).
    implies: Tuple[str, ...] = field(default=())


def _s(name, categories, aliases=(), ambiguous=(), github_language=None, implies=()):
    cats = (categories,) if isinstance(categories, str) else tuple(categories)
    return Skill(name, cats, tuple(aliases), tuple(ambiguous), github_language, tuple(implies))


SKILLS: Tuple[Skill, ...] = (
    # ── Languages ──────────────────────────────────────────────────────
    _s("python", ("backend", "ai_ml"), ["py", "python3"], github_language="Python"),
    _s(
        "javascript",
        ("frontend", "backend"),
        ["js", "ecmascript", "es6"],
        github_language="JavaScript",
    ),
    _s("typescript", ("frontend", "backend"), ["ts"], github_language="TypeScript"),
    _s("java", "backend", ["jvm"], github_language="Java"),
    _s("kotlin", ("backend", "mobile"), ["kt"], github_language="Kotlin"),
    _s("go", ("backend", "devops"), ["golang"], ambiguous=["go"], github_language="Go"),
    _s("rust", "systems", ["rustlang"], github_language="Rust"),
    _s("c", "systems", ambiguous=["c"], github_language="C"),
    _s("cpp", "systems", ["c++", "cplusplus"], github_language="C++"),
    _s("csharp", "backend", ["c#", "c-sharp", "c sharp", "dotnet", ".net"], github_language="C#"),
    _s("ruby", "backend", ["rb"], github_language="Ruby"),
    _s("php", "backend", github_language="PHP"),
    _s("swift", "mobile", ambiguous=["swift"], github_language="Swift"),
    _s("dart", "mobile", ambiguous=["dart"], github_language="Dart"),
    _s("scala", "backend", github_language="Scala"),
    _s("r", "ai_ml", ["rstats", "rlang"], ambiguous=["r"], github_language="R"),
    _s("elixir", "backend", github_language="Elixir"),
    _s("haskell", "backend", github_language="Haskell"),
    _s("lua", "systems", github_language="Lua"),
    _s("zig", "systems", github_language="Zig"),
    _s("shell", "devops", ["bash", "zsh", "shell script"], github_language="Shell"),
    _s("html", "frontend", ["html5"], github_language="HTML"),
    _s("css", "frontend", ["css3", "scss", "sass"], ambiguous=["less"], github_language="CSS"),
    _s("sql", "database", ["plpgsql", "tsql"]),
    _s(
        "jupyter",
        "ai_ml",
        ["jupyter notebook", "ipynb"],
        ambiguous=["notebook"],
        github_language="Jupyter Notebook",
    ),
    _s("assembly", "systems", ["asm"], github_language="Assembly"),
    # ── Frontend ───────────────────────────────────────────────────────
    _s(
        "react",
        "frontend",
        ["reactjs", "react.js", "jsx", "tsx"],
        implies=["javascript", "typescript"],
    ),
    _s(
        "vue",
        "frontend",
        ["vuejs", "vue.js", "vue3"],
        github_language="Vue",
        implies=["javascript", "typescript"],
    ),
    _s("angular", "frontend", ["angularjs"], implies=["typescript", "javascript"]),
    _s(
        "svelte",
        "frontend",
        ["sveltekit"],
        github_language="Svelte",
        implies=["javascript", "typescript"],
    ),
    _s("nextjs", "frontend", ["next.js", "next js"], implies=["javascript", "typescript"]),
    _s("nuxt", "frontend", ["nuxtjs", "nuxt.js"], implies=["javascript", "typescript"]),
    _s("tailwind", "frontend", ["tailwindcss"]),
    _s("redux", "frontend"),
    # Bundlers are separate skills: searching "vite" must not become "webpack".
    _s("webpack", "frontend"),
    _s("vite", "frontend", ["vitejs"]),
    _s("esbuild", "frontend"),
    _s("rollup", "frontend", ["rollupjs"]),
    _s("graphql", ("frontend", "backend"), ["gql"]),
    _s(
        "frontend",
        "frontend",
        [
            "front-end",
            "front end",
            "ui",
            "ux",
            "web ui",
            "user interface",
            "web development",
            "web app",
            "website",
        ],
    ),
    _s("fullstack", ("frontend", "backend"), ["full stack", "full-stack"]),
    _s("accessibility", "frontend", ["a11y", "wcag", "aria"]),
    # ── Backend ────────────────────────────────────────────────────────
    _s(
        "nodejs",
        "backend",
        ["node.js", "node js", "nodejs"],
        ambiguous=["node"],
        implies=["javascript", "typescript"],
    ),
    _s(
        "express",
        "backend",
        ["expressjs", "express.js"],
        ambiguous=["express"],
        implies=["javascript", "typescript"],
    ),
    _s("django", "backend", implies=["python"]),
    _s("flask", "backend", implies=["python"]),
    _s("fastapi", "backend", implies=["python"]),
    _s("spring", "backend", ["spring boot", "springboot"], ambiguous=["spring"], implies=["java"]),
    _s("rails", "backend", ["ruby on rails", "ror"], implies=["ruby"]),
    _s("laravel", "backend", implies=["php"]),
    _s("aspnet", "backend", ["asp.net", "asp.net core"], implies=["csharp"]),
    _s("backend", "backend", ["back-end", "back end", "server-side", "server side"]),
    _s(
        "api", "backend", ["rest api", "rest-api", "restful", "openapi", "grpc"], ambiguous=["rest"]
    ),
    _s("microservices", "backend", ["microservice"]),
    # ── Database ───────────────────────────────────────────────────────
    _s("postgresql", "database", ["postgres", "psql", "pgvector"]),
    _s("mysql", "database", ["mariadb"]),
    _s("sqlite", "database", ["sqlite3"]),
    _s("mongodb", "database", ["mongo"]),
    _s("redis", "database"),
    _s("elasticsearch", "database", ["opensearch"], ambiguous=["elastic"]),
    _s("cassandra", "database"),
    _s("orm", "database", ["sqlalchemy", "prisma", "typeorm", "sequelize", "hibernate"]),
    _s(
        "database",
        "database",
        ["db", "databases", "nosql"],
        ambiguous=["query", "queries", "migration", "migrations"],
    ),
    # ── DevOps / cloud ─────────────────────────────────────────────────
    _s(
        "docker",
        "devops",
        ["dockerfile", "docker-compose", "docker compose"],
        ambiguous=["container", "containers"],
    ),
    _s("kubernetes", "devops", ["k8s", "helm", "kubectl"]),
    _s("terraform", "devops", ["opentofu", "hcl"]),
    _s("ansible", "devops"),
    _s(
        "ci-cd",
        "devops",
        ["ci", "ci/cd", "github actions", "github-actions", "jenkins", "gitlab ci"],
        ambiguous=["cd", "pipeline"],
    ),
    _s("aws", "devops", ["amazon web services", "s3", "ec2"], ambiguous=["lambda"]),
    _s("gcp", "devops", ["google cloud", "gke", "bigquery"]),
    _s("azure", "devops"),
    _s("linux", ("devops", "systems"), ["unix", "posix"]),
    _s("nginx", "devops"),
    _s(
        "devops",
        "devops",
        ["infrastructure", "sre", "observability"],
        ambiguous=["deployment", "deploy", "cloud"],
    ),
    # ── AI / ML / data ─────────────────────────────────────────────────
    _s("pytorch", "ai_ml", ["torch"], implies=["python"]),
    _s("tensorflow", "ai_ml", ["keras"], ambiguous=["tf"], implies=["python"]),
    _s("scikit-learn", "ai_ml", ["sklearn", "scikit learn"], implies=["python"]),
    _s("pandas", "ai_ml", implies=["python"]),
    _s("numpy", "ai_ml", implies=["python"]),
    _s("transformers", "ai_ml", ["huggingface", "hugging face"]),
    _s("llm", "ai_ml", ["llms", "large language model", "openai", "gpt", "rag", "langchain"]),
    _s(
        "machine-learning",
        "ai_ml",
        ["machine learning", "ml", "deep learning", "deep-learning", "ai", "neural network"],
    ),
    _s("nlp", "ai_ml", ["natural language processing"]),
    _s("computer-vision", "ai_ml", ["computer vision", "opencv"], ambiguous=["cv"]),
    _s("data-science", "ai_ml", ["data science", "data analysis", "analytics"]),
    # ── Mobile ─────────────────────────────────────────────────────────
    _s("android", "mobile", implies=["kotlin"]),
    _s("ios", "mobile", ["iphone", "ipad", "swiftui", "uikit"], implies=["swift"]),
    _s("react-native", "mobile", ["react native", "expo"], implies=["javascript", "typescript"]),
    _s("flutter", "mobile", implies=["dart"]),
    _s("mobile", "mobile", ["mobile app", "mobile apps"]),
    # ── Systems ────────────────────────────────────────────────────────
    _s("embedded", "systems", ["firmware", "microcontroller", "arduino", "rtos"]),
    _s("kernel", "systems", ["syscall"], ambiguous=["driver", "drivers"]),
    _s("webassembly", "systems", ["wasm"]),
    _s("systems", "systems", ["low-level", "low level", "systems programming"]),
)

_BY_NAME: Dict[str, Skill] = {s.name: s for s in SKILLS}

_TOKEN_RE = re.compile(r"[a-z0-9.#+/][a-z0-9.#+/\-]*")


def tokenize(text: str) -> List[str]:
    """Lowercase word tokens; keeps c++, c#, .net, node.js, ci/cd intact."""
    tokens = []
    for tok in _TOKEN_RE.findall((text or "").lower()):
        tok = tok.rstrip(".-/")
        if tok and tok not in {".", "/"}:
            tokens.append(tok)
    return tokens


def _phrase(alias: str) -> Tuple[str, ...]:
    return tuple(tokenize(alias))


# phrase (token tuple) -> (canonical name, ambiguous?)
_PHRASES: Dict[Tuple[str, ...], Tuple[str, bool]] = {}
for _skill in SKILLS:
    for _alias in (_skill.name, *_skill.aliases, *_skill.ambiguous):
        _key = _phrase(_alias)
        if _key:
            _PHRASES.setdefault(_key, (_skill.name, _alias in _skill.ambiguous))
_MAX_PHRASE = max(len(k) for k in _PHRASES)

_GITHUB_LANGUAGE_TO_SKILL = {s.github_language.lower(): s.name for s in SKILLS if s.github_language}


def get(name: str) -> Optional[Skill]:
    return _BY_NAME.get(name)


def canonical(term: str) -> Optional[str]:
    """Canonical skill for a structured value (any alias accepted), else None."""
    if not term:
        return None
    lowered = term.strip().lower()
    if lowered in _GITHUB_LANGUAGE_TO_SKILL:
        return _GITHUB_LANGUAGE_TO_SKILL[lowered]
    hit = _PHRASES.get(_phrase(lowered))
    return hit[0] if hit else None


def normalize(terms: Iterable[str]) -> Set[str]:
    """Canonical names for known terms; unknown terms kept as lowercase strings.

    Unknown values (an unusual repo topic, say) still match the same value on
    the other side, so they are kept rather than dropped.
    """
    out: Set[str] = set()
    for term in terms or ():
        if not isinstance(term, str) or not term.strip():
            continue
        out.add(canonical(term) or term.strip().lower())
    return out


def extract_skills(text: str, allow_ambiguous: bool = False) -> List[str]:
    """Skills mentioned in free text, by longest whole-phrase match, in order."""
    tokens = tokenize(text)
    found: List[str] = []
    seen: Set[str] = set()
    i = 0
    while i < len(tokens):
        for n in range(min(_MAX_PHRASE, len(tokens) - i), 0, -1):
            hit = _PHRASES.get(tuple(tokens[i : i + n]))
            if hit and (allow_ambiguous or not hit[1]):
                if hit[0] not in seen:
                    seen.add(hit[0])
                    found.append(hit[0])
                i += n
                break
        else:
            i += 1
    return found


def categories_for(skills: Iterable[str]) -> Dict[str, List[str]]:
    """Group canonical skills by category."""
    grouped: Dict[str, List[str]] = {}
    for name in skills:
        skill = _BY_NAME.get(name)
        if not skill:
            continue
        for cat in skill.categories:
            bucket = grouped.setdefault(cat, [])
            if name not in bucket:
                bucket.append(name)
    return grouped


def languages_for(skills: Iterable[str]) -> List[str]:
    """Programming languages among ``skills``, plus languages implied by frameworks."""
    langs: List[str] = []
    for name in skills:
        skill = _BY_NAME.get(name)
        if not skill:
            continue
        for candidate in (name, *skill.implies):
            cand = _BY_NAME.get(candidate)
            if cand and cand.github_language and candidate not in langs:
                langs.append(candidate)
    return langs


def is_language(name: str) -> bool:
    skill = _BY_NAME.get(name)
    return bool(skill and skill.github_language)


def github_language(name: str) -> Optional[str]:
    """GitHub's repository language name for a skill ("cpp" -> "C++")."""
    canon = canonical(name) or name
    skill = _BY_NAME.get(canon)
    return skill.github_language if skill else None


def search_qualifier(language: str) -> str:
    """``language:`` qualifier for GitHub search, quoting names with spaces."""
    name = github_language(language) or language
    return f'language:"{name}"' if re.search(r"[^A-Za-z0-9-]", name) else f"language:{name.lower()}"

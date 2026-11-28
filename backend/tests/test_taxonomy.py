"""The shared skill taxonomy: whole-token matching, no substring false positives."""

import pytest
from app.services import taxonomy
from app.services.skill_service import build_skill_fingerprint, extract_required_skills


class TestNoSubstringFalsePositives:
    """Each of these was misclassified by the old `keyword in text` matching."""

    def test_javascript_is_not_java(self):
        assert "java" not in taxonomy.extract_skills("Fix the javascript bundler")

    def test_django_is_not_go(self):
        assert "go" not in taxonomy.extract_skills("Django admin crash", allow_ambiguous=True)

    def test_words_with_c_are_not_systems(self):
        cats = taxonomy.categories_for(taxonomy.extract_skills("Fix CSS in the docs component"))
        assert "systems" not in cats

    def test_r_is_not_every_word_with_r(self):
        assert "r" not in taxonomy.extract_skills("Refactor the router", allow_ambiguous=True)


class TestAmbiguousWords:
    def test_english_go_ignored_in_issue_text(self):
        assert taxonomy.extract_skills("Let's go fix the C++ parser") == ["cpp"]

    def test_go_accepted_in_search_box(self):
        assert "go" in taxonomy.extract_skills("go cli issues", allow_ambiguous=True)

    def test_go_accepted_as_structured_value(self):
        assert taxonomy.canonical("Go") == "go"

    def test_express_interest_is_not_expressjs(self):
        assert "express" not in taxonomy.extract_skills("Express interest in the RFC")


class TestCanonicalNames:
    @pytest.mark.parametrize(
        "term,expected",
        [
            ("C++", "cpp"),
            ("C#", "csharp"),
            (".NET", "csharp"),
            ("Jupyter Notebook", "jupyter"),
            ("node.js", "nodejs"),
            ("k8s", "kubernetes"),
            ("react native", "react-native"),
            ("Postgres", "postgresql"),
            ("some-unknown-topic", None),
        ],
    )
    def test_canonical(self, term, expected):
        assert taxonomy.canonical(term) == expected

    def test_longest_phrase_wins(self):
        assert taxonomy.extract_skills("react native crash") == ["react-native"]
        assert taxonomy.extract_skills("ruby on rails upgrade") == ["rails"]

    def test_frameworks_imply_languages(self):
        assert taxonomy.languages_for(["django", "react", "docker"]) == [
            "python",
            "javascript",
            "typescript",
        ]

    def test_normalize_keeps_unknown_terms(self):
        assert taxonomy.normalize(["Python", "cli-tools"]) == {"python", "cli-tools"}


class TestGitHubSearchQualifier:
    def test_plain_language(self):
        assert taxonomy.search_qualifier("python") == "language:python"

    @pytest.mark.parametrize(
        "lang,expected",
        [("c++", 'language:"C++"'), ("jupyter notebook", 'language:"Jupyter Notebook"')],
    )
    def test_symbols_and_spaces_are_quoted(self, lang, expected):
        assert taxonomy.search_qualifier(lang) == expected


class TestSkillServiceUsesTaxonomy:
    async def test_issue_skills_and_categories(self):
        req = await extract_required_skills(
            "Fix JavaScript date picker", "The React component breaks in Safari", ["bug"]
        )
        assert set(req["skills"]) >= {"javascript", "react"}
        assert "java" not in req["skills"]
        assert "frontend" in req["categories"]
        # React projects are written in JavaScript or TypeScript.
        assert req["languages"] == ["javascript", "typescript"]

    async def test_fingerprint_categories_are_precise(self):
        repos = [
            {"name": "site", "language": "JavaScript", "topics": ["react"], "fork": False},
            {"name": "api", "language": "Python", "topics": ["fastapi"], "fork": False},
        ]
        fp = await build_skill_fingerprint(repos)
        assert "systems" not in fp["categories"]
        assert {"javascript", "python", "react", "fastapi"} <= set(fp["top_skills"])


class TestEverydayWords:
    @pytest.mark.parametrize(
        "text",
        [
            "making issue discovery less random",
            "the rest of the docs",
            "each node in the tree",
            "a container div with padding",
            "this query is unclear",
            "my CV and cover letter",
        ],
    )
    def test_plain_english_is_not_a_skill(self, text):
        assert taxonomy.extract_skills(text) == []

    def test_still_counts_in_search_and_structured_fields(self):
        assert "nodejs" in taxonomy.extract_skills("node api", allow_ambiguous=True)
        assert taxonomy.canonical("less") == "css"


class TestReviewFindings:
    def test_vite_is_not_webpack(self):
        assert taxonomy.canonical("vite") == "vite"
        assert taxonomy.extract_skills("migrate the build to Vite") == ["vite"]

    def test_react_query_keeps_typescript_repositories(self):
        assert set(taxonomy.languages_for(["react"])) == {"javascript", "typescript"}

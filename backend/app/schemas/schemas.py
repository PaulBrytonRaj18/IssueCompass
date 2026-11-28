from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

# ─── Auth Schemas ────────────────────────────────────────────


class GitHubTokenExchange(BaseModel):
    """Login request: the GitHub OAuth access token obtained by NextAuth.

    The backend verifies it with GitHub and takes the user's identity from
    GitHub's answer. Profile fields are never accepted from the client.
    """

    github_access_token: str = Field(min_length=1, max_length=512)

    model_config = ConfigDict(extra="forbid")


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    expires_in: int  # seconds until access_token expires
    token_type: str = "bearer"
    user: "UserPublic"


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=20, max_length=200)

    model_config = ConfigDict(extra="forbid")


class LogoutRequest(RefreshRequest):
    pass


# ─── User Schemas ────────────────────────────────────────────


class UserPublic(BaseModel):
    id: int
    github_username: str
    github_avatar_url: Optional[str] = None
    github_name: Optional[str] = None
    github_bio: Optional[str] = None
    public_repos: int = 0
    followers: int = 0
    skill_json: Optional[Dict[str, Any]] = None
    skill_last_updated: Optional[datetime] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class SkillFingerprint(BaseModel):
    languages: Dict[str, float]  # language -> confidence 0-1
    topics: List[str]
    categories: Dict[str, List[str]]  # "frontend", "backend", "devops", etc.
    experience_level: str  # beginner, intermediate, advanced
    top_skills: List[str]
    total_repos: int
    total_stars_received: int


# ─── Repository Schemas ──────────────────────────────────────


class RepositoryPublic(BaseModel):
    # None for repositories that only exist on GitHub (live results).
    id: Optional[int] = None
    full_name: str
    name: str
    description: Optional[str] = None
    owner_login: str
    html_url: str
    stars: int = 0
    primary_language: Optional[str] = None
    topics: Optional[List[str]] = None

    model_config = ConfigDict(from_attributes=True)

    @field_validator("stars", mode="before")
    @classmethod
    def _unknown_stars_as_zero(cls, v):
        # Repositories seen only in search results have no star count (None).
        return v or 0


# ─── Issue Schemas ───────────────────────────────────────────


class IssuePublic(BaseModel):
    # None for live GitHub results that are not stored yet; they can't be
    # saved until indexed. github_id is always present and unique.
    id: Optional[int] = None
    github_id: int
    number: int
    title: str
    body: Optional[str] = None
    html_url: str
    state: str
    labels: Optional[List[str]] = None
    is_good_first_issue: bool = False
    is_help_wanted: bool = False
    required_skills: Optional[Dict[str, Any]] = None
    complexity_score: float = 0.5
    comments: int = 0
    created_at: Optional[datetime] = None
    repository: Optional[RepositoryPublic] = None

    model_config = ConfigDict(from_attributes=True)


class MatchedIssue(BaseModel):
    issue: IssuePublic
    match_score: float
    matching_skills: List[str]
    why_matched: str
    is_live_result: bool = False
    live_fetched_at: Optional[str] = None


class IssueMatchResponse(BaseModel):
    matches: List[MatchedIssue]
    total: int
    user_skills: Optional[SkillFingerprint] = None


# ─── Search & Trending Schemas ──────────────────────────────


class SmartSearchResult(BaseModel):
    matches: List[MatchedIssue]
    total: int
    query: str
    intent: Optional[Dict[str, Any]] = None
    personalized: bool = False


class TrendingResult(BaseModel):
    matches: List[MatchedIssue]
    total: int
    language: Optional[str] = None


TokenResponse.model_rebuild()

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


def _find_env_file() -> str:
    candidates = [
        Path.cwd() / ".env",
        Path(__file__).parent.parent.parent / ".env",
        Path(__file__).parent.parent.parent.parent / ".env",
    ]
    for p in candidates:
        if p.exists():
            return str(p)
    return ".env"


class Settings(BaseSettings):
    # App
    APP_NAME: str = "IssueCompass"
    APP_VERSION: str = "1.0.0"
    DEBUG: bool = False

    # CORS (accepts both ALLOWED_ORIGINS and common misspelling ALLOW_ORIGINS)
    ALLOWED_ORIGINS: str = "http://localhost:3000"
    ALLOW_ORIGINS: str = ""
    FRONTEND_URL: str = ""

    # Metrics
    METRICS_API_KEY: str = ""

    # Proxies whose X-Forwarded-For is trusted for the client IP (comma
    # separated, or "*" when only the platform's proxy can reach the app,
    # as on Render).
    TRUSTED_PROXY_IPS: str = "127.0.0.1"

    # Admins: comma-separated GitHub usernames allowed to trigger indexing
    ADMIN_GITHUB_USERNAMES: str = ""

    # Database
    DATABASE_URL: str = "postgresql://issuecompass:issuecompass@localhost:5432/issuecompass"
    DB_SSL_MODE: str = "require"

    # Connection pool
    # DB_POOL_SIZE=0  → NullPool (safe default for PgBouncer transaction/statement mode)
    # DB_POOL_SIZE>0  → QueuePool (use only for a direct database or session-mode PgBouncer)
    DB_POOL_SIZE: int = 0
    DB_POOL_OVERFLOW: int = 10
    DB_POOL_TIMEOUT: int = 30

    # Redis
    REDIS_URL: str = "redis://localhost:6379"
    REDIS_SOCKET_TIMEOUT: int = 3
    REDIS_SOCKET_CONNECT_TIMEOUT: int = 3
    REDIS_RETRY_ON_TIMEOUT: bool = True
    REDIS_MAX_CONNECTIONS: int = 50
    REDIS_PREFIX: str = "ic:"

    # GitHub
    GITHUB_TOKEN: str = ""
    OAUTH_GITHUB_CLIENT_ID: str = ""
    OAUTH_GITHUB_CLIENT_SECRET: str = ""
    GITHUB_API_BASE: str = "https://api.github.com"
    GITHUB_GRAPHQL_URL: str = "https://api.github.com/graphql"

    # Sentry
    SENTRY_DSN: str = ""

    # JWT
    SECRET_KEY: str = "change_this_in_production_use_random_string"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15
    REFRESH_TOKEN_EXPIRE_DAYS: int = 30

    # Groq AI
    GROQ_API_KEY: str = ""
    GROQ_API_BASE: str = "https://api.groq.com/openai/v1"
    GROQ_MODEL: str = "llama-3.3-70b-versatile"
    GROQ_EMBED_MODEL: str = ""
    AI_ENABLED: bool = True

    # Jina AI (embeddings)
    JINA_API_KEY: str = ""
    JINA_API_BASE: str = "https://api.jina.ai/v1"
    JINA_EMBED_MODEL: str = "jina-embeddings-v3"
    JINA_EMBED_DIMS: int = 128
    EMBEDDINGS_ENABLED: bool = True

    # ARQ Worker
    WORKER_CONCURRENCY: int = 4
    WORKER_CRON_INDEX_INTERVAL: int = 3600
    WORKER_CRON_SEARCH_CHECK_INTERVAL: int = 1800

    # Ranking weights (see app/services/scoring_service.py). Relative values
    # matter; they don't need to sum to 1.
    SCORE_WEIGHT_SEMANTIC: float = 0.30
    SCORE_WEIGHT_SKILL_OVERLAP: float = 0.25
    SCORE_WEIGHT_DIFFICULTY_FIT: float = 0.15
    SCORE_WEIGHT_REPO_ACTIVITY: float = 0.10
    SCORE_WEIGHT_POPULARITY: float = 0.10
    SCORE_WEIGHT_FRESHNESS: float = 0.10
    # Live GitHub results scoring at least this are stored by the worker.
    PERSIST_LIVE_SCORE_THRESHOLD: float = 0.5

    @property
    def admin_usernames(self) -> set[str]:
        return {u.strip().lower() for u in self.ADMIN_GITHUB_USERNAMES.split(",") if u.strip()}

    model_config = SettingsConfigDict(env_file=_find_env_file(), extra="ignore")

    def check_errors(self) -> list[str]:
        errors: list[str] = []
        if not self.SECRET_KEY or self.SECRET_KEY == "change_this_in_production_use_random_string":
            errors.append(
                "SECRET_KEY is not set or still default. "
                'Generate one with: python3 -c "import secrets; print(secrets.token_hex(32))"'
            )
        if not self.GITHUB_TOKEN:
            errors.append(
                "GITHUB_TOKEN is required. Create one at https://github.com/settings/tokens "
                "(scopes: public_repo, read:user)"
            )
        if self.EMBEDDINGS_ENABLED and not self.JINA_API_KEY:
            errors.append(
                "JINA_API_KEY is required when EMBEDDINGS_ENABLED=true. "
                "Get one at https://jina.ai/embeddings"
            )
        return errors


@lru_cache()
def get_settings() -> Settings:
    return Settings()

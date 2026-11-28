from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import security
from app.core.cache import cache_delete, cache_get, cache_set
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.ratelimit import limiter
from app.core.security import create_access_token  # noqa: F401  (re-export)
from app.models.models import User
from app.schemas.schemas import (
    GitHubTokenExchange,
    LogoutRequest,
    RefreshRequest,
    TokenResponse,
    UserPublic,
)
from app.services import github_service

router = APIRouter(prefix="/auth", tags=["auth"])


def _token_response(tokens: security.IssuedTokens, user: User) -> TokenResponse:
    return TokenResponse(
        access_token=tokens.access_token,
        refresh_token=tokens.refresh_token,
        expires_in=tokens.expires_in,
        token_type="bearer",
        user=UserPublic.model_validate(user),
    )


@router.post("/github/callback", response_model=TokenResponse)
# All sign-ins arrive from the NextAuth server's IP, so the per-IP limit is
# generous; every call also needs a token GitHub accepts.
@limiter.limit("120/minute")
async def github_callback(
    request: Request,
    body: GitHubTokenExchange,
    db: AsyncSession = Depends(get_db),
):
    """
    Exchange a GitHub OAuth access token for an IssueCompass session.

    Called server-to-server by NextAuth after the GitHub OAuth flow. The
    token is checked against GitHub's /user endpoint and the account is
    created or updated from GitHub's answer, so a client cannot claim
    someone else's identity.
    """
    try:
        profile = await github_service.verify_oauth_token(body.github_access_token)
    except github_service.InvalidGitHubTokenError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="GitHub rejected the access token. Please sign in again.",
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not verify the sign-in with GitHub. Try again shortly.",
        ) from exc

    github_id = int(profile["id"])
    result = await db.execute(select(User).where(User.github_id == github_id))
    user = result.scalar_one_or_none()

    if user is None:
        user = User(github_id=github_id)
        db.add(user)

    user.github_username = profile["login"]
    user.github_avatar_url = profile.get("avatar_url")
    user.github_name = profile.get("name")
    user.github_bio = profile.get("bio")
    user.github_location = profile.get("location")
    user.github_blog = profile.get("blog")
    if profile.get("email"):
        user.email = profile["email"]
    user.public_repos = profile.get("public_repos") or 0
    user.followers = profile.get("followers") or 0
    user.last_login = datetime.now(timezone.utc)

    await db.flush()
    tokens = await security.start_session(db, user.id)
    await db.commit()
    await db.refresh(user)

    await cache_delete(f"auth:me:{user.id}")
    return _token_response(tokens, user)


@router.get("/me", response_model=UserPublic)
@limiter.limit("30/minute")
async def get_me(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get current user profile. Cached for 30 seconds."""
    user = current_user
    cache_key = f"auth:me:{user.id}"

    cached = await cache_get(cache_key)
    if cached:
        return UserPublic(**cached)

    result = UserPublic.model_validate(user)
    await cache_set(cache_key, result.model_dump(), ttl=30)
    return result


@router.post("/refresh", response_model=TokenResponse)
@limiter.limit("120/minute")
async def refresh_token(
    request: Request,
    body: RefreshRequest,
    db: AsyncSession = Depends(get_db),
):
    """
    Exchange a refresh token for a new access token and a new refresh token.

    Each refresh token works once. Replaying a used one (outside a 30 s
    grace window for parallel refreshes) revokes the whole session.
    """
    try:
        tokens = await security.rotate_refresh_token(db, body.refresh_token)
    except security.InvalidRefreshTokenError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Your session has ended. Please sign in again.",
        )
    user_id = int(security.decode_access_token(tokens.access_token)["sub"])
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one()
    user.last_login = datetime.now(timezone.utc)
    await db.commit()
    return _token_response(tokens, user)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("60/minute")
async def logout(
    request: Request,
    body: LogoutRequest,
    db: AsyncSession = Depends(get_db),
):
    """End a session: its refresh token stops working and its access tokens are rejected.

    Always answers 204, so it can't be used to probe which tokens exist.
    """
    session_id = await security.session_for_refresh_token(db, body.refresh_token)
    if session_id:
        await security.revoke_session(db, session_id, "logout")
        await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)

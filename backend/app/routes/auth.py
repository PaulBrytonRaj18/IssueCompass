from datetime import datetime, timedelta, timezone
from typing import Optional

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import cache_delete, cache_get, cache_set
from app.core.config import get_settings
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.ratelimit import limiter
from app.models.models import User
from app.schemas.schemas import GitHubTokenExchange, TokenResponse, UserPublic
from app.services import github_service

router = APIRouter(prefix="/auth", tags=["auth"])
settings = get_settings()

TOKEN_COOKIE_NAME = "ic_token"


def _set_token_cookie(response: Response, token: str, request: Request | None = None) -> None:
    max_age = settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60
    # Only set Secure if the request came over HTTPS.
    # Browsers reject Secure cookies on http://localhost, which breaks local dev entirely.
    is_secure = settings.COOKIE_SECURE and (request is None or request.url.scheme == "https")
    response.set_cookie(
        key=TOKEN_COOKIE_NAME,
        value=token,
        max_age=max_age,
        httponly=True,
        samesite="strict",
        secure=is_secure,
        path="/",
    )


def _unset_token_cookie(response: Response) -> None:
    response.delete_cookie(
        key=TOKEN_COOKIE_NAME,
        path="/",
    )


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None):
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (
        expires_delta or timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.ALGORITHM)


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

    await db.commit()
    await db.refresh(user)

    await cache_delete(f"auth:me:{user.id}")

    access_token = create_access_token({"sub": str(user.id)})

    resp = TokenResponse(
        access_token=access_token,
        token_type="bearer",
        user=UserPublic.model_validate(user),
    )
    response = Response(
        content=resp.model_dump_json(),
        media_type="application/json",
        status_code=200,
    )
    _set_token_cookie(response, access_token, request)
    return response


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
async def refresh_token(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Refresh the access token. Returns a new JWT."""
    current_user.last_login = datetime.now(timezone.utc)
    await db.commit()
    new_token = create_access_token({"sub": str(current_user.id)})

    await cache_delete(f"auth:me:{current_user.id}")

    resp = TokenResponse(
        access_token=new_token,
        token_type="bearer",
        user=UserPublic.model_validate(current_user),
    )
    response = Response(
        content=resp.model_dump_json(),
        media_type="application/json",
        status_code=200,
    )
    _set_token_cookie(response, new_token, request)
    return response

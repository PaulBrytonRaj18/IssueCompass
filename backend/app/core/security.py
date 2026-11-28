"""Session tokens: short-lived access JWTs and rotating refresh tokens.

* Access token: HS256 JWT, ``ACCESS_TOKEN_EXPIRE_MINUTES`` (15 min) long,
  claims ``sub`` (user id), ``sid`` (auth session id), ``type="access"``.
  Rejected as soon as its session is revoked.
* Refresh token: 256 random bits, returned once, stored only as SHA-256.
  Each refresh uses it up and returns a new one (rotation). Presenting a
  used token again outside a short grace window means it was copied, so
  the whole session is revoked.

The grace window exists because NextAuth may refresh twice in parallel
(two tabs, two requests); the second, near-simultaneous use is treated as
legitimate rather than as theft.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

import jwt
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.models import AuthSession, RefreshToken

REFRESH_REUSE_GRACE = timedelta(seconds=30)


class InvalidRefreshTokenError(Exception):
    """Unknown, expired, revoked or reused refresh token."""


@dataclass
class IssuedTokens:
    access_token: str
    refresh_token: str
    expires_in: int
    session_id: str


def _now() -> datetime:
    return datetime.now(timezone.utc)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    """Signed access JWT. ``data`` must contain ``sub`` and ``sid``."""
    settings = get_settings()
    now = _now()
    claims = {
        **data,
        "type": "access",
        "iat": now,
        "exp": now
        + (
            expires_delta
            if expires_delta is not None
            else timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
        ),
    }
    return jwt.encode(claims, settings.SECRET_KEY, algorithm=settings.ALGORITHM)


def decode_access_token(token: str) -> dict:
    """Claims of a valid access token; raises jwt.PyJWTError otherwise."""
    settings = get_settings()
    claims = jwt.decode(
        token,
        settings.SECRET_KEY,
        algorithms=[settings.ALGORITHM],
        options={"require": ["exp", "sub", "sid"]},
    )
    if claims.get("type") != "access":
        raise jwt.InvalidTokenError("not an access token")
    return claims


async def _new_refresh_token(db: AsyncSession, session_id: str) -> str:
    token = secrets.token_urlsafe(32)
    db.add(
        RefreshToken(
            session_id=session_id,
            token_hash=hash_token(token),
            expires_at=_now() + timedelta(days=get_settings().REFRESH_TOKEN_EXPIRE_DAYS),
        )
    )
    return token


def _issue(user_id: int, session_id: str, refresh_token: str) -> IssuedTokens:
    minutes = get_settings().ACCESS_TOKEN_EXPIRE_MINUTES
    return IssuedTokens(
        access_token=create_access_token({"sub": str(user_id), "sid": session_id}),
        refresh_token=refresh_token,
        expires_in=minutes * 60,
        session_id=session_id,
    )


async def start_session(db: AsyncSession, user_id: int) -> IssuedTokens:
    """New session for a sign-in. Caller commits."""
    session = AuthSession(id=str(uuid.uuid4()), user_id=user_id, last_used_at=_now())
    db.add(session)
    await db.flush()
    refresh = await _new_refresh_token(db, session.id)
    return _issue(user_id, session.id, refresh)


async def revoke_session(db: AsyncSession, session_id: str, reason: str) -> None:
    await db.execute(
        update(AuthSession)
        .where(AuthSession.id == session_id, AuthSession.revoked_at.is_(None))
        .values(revoked_at=_now(), revoked_reason=reason)
    )


async def rotate_refresh_token(db: AsyncSession, presented: str) -> IssuedTokens:
    """Use up ``presented`` and return new tokens. Caller commits.

    Raises InvalidRefreshTokenError (after revoking the session when the
    token was replayed).
    """
    now = _now()
    token_hash = hash_token(presented)

    # Atomically claim the token: exactly one caller can flip used_at.
    claimed = (
        await db.execute(
            update(RefreshToken)
            .where(RefreshToken.token_hash == token_hash, RefreshToken.used_at.is_(None))
            .values(used_at=now)
            .returning(RefreshToken.session_id, RefreshToken.expires_at)
        )
    ).first()

    if claimed is None:
        row = (
            await db.execute(select(RefreshToken).where(RefreshToken.token_hash == token_hash))
        ).scalar_one_or_none()
        if row is None:
            raise InvalidRefreshTokenError("unknown refresh token")
        if row.used_at is not None and now - row.used_at > REFRESH_REUSE_GRACE:
            await revoke_session(db, row.session_id, "refresh_token_reuse")
            await db.commit()
            raise InvalidRefreshTokenError("refresh token reused; session revoked")
        session_id, expires_at = row.session_id, row.expires_at
    else:
        session_id, expires_at = claimed

    if expires_at <= now:
        raise InvalidRefreshTokenError("refresh token expired")

    session = (
        await db.execute(select(AuthSession).where(AuthSession.id == session_id))
    ).scalar_one_or_none()
    if session is None or session.revoked_at is not None:
        raise InvalidRefreshTokenError("session revoked")

    session.last_used_at = now
    refresh = await _new_refresh_token(db, session_id)
    return _issue(session.user_id, session_id, refresh)


async def session_for_refresh_token(db: AsyncSession, presented: str) -> Optional[str]:
    row = (
        await db.execute(
            select(RefreshToken.session_id).where(RefreshToken.token_hash == hash_token(presented))
        )
    ).first()
    return row[0] if row else None

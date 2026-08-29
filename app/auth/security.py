"""Password hashing, session issuance, and the request dependencies.

argon2id rather than bcrypt: it is memory-hard, so cracking it on a GPU costs
far more, and it has no silent 72-byte input truncation. See DECISIONS.md.

Sessions are server-side rows rather than JWTs. Logging someone out is a DELETE,
which a signed token cannot offer without a blocklist lookup -- and a blocklist
lookup is the database round-trip a JWT was supposed to avoid.
"""

import secrets
from datetime import timedelta

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import Depends, HTTPException, Request, Response
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import COOKIE_SECURE, SESSION_COOKIE, SESSION_DAYS
from app.crypto import hash_token
from app.db import get_db
from app.models import Session, User, utcnow

_hasher = PasswordHasher()

def hash_password(password: str) -> str:
    return _hasher.hash(password)

def verify_password(stored_hash: str | None, password: str) -> bool:
    """Constant-ish time check that tolerates a missing hash.

    stored_hash is None for accounts created through Google. Returning False
    rather than raising means the login route can treat "wrong password" and
    "this account has no password" identically, which is what stops the response
    from telling an attacker which accounts are Google-only.
    """
    if not stored_hash:
        return False
    try:
        _hasher.verify(stored_hash, password)
        return True
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False

def needs_rehash(stored_hash: str) -> bool:
    """True when argon2 parameters have moved on since this hash was written."""
    try:
        return _hasher.check_needs_rehash(stored_hash)
    except InvalidHashError:
        return False

async def issue_session(db: AsyncSession, user: User, response: Response) -> Session:
    """Create a session row and set the cookie that points at it."""

    token = secrets.token_urlsafe(32)
    session = Session(
        id=hash_token(token),
        user_id=user.id,
        expires_at=utcnow() + timedelta(days=SESSION_DAYS),
    )
    db.add(session)
    await db.commit()
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=SESSION_DAYS * 86400,

        httponly=True,

        samesite="lax",
        secure=COOKIE_SECURE,
        path="/",
    )
    return session

async def revoke_session(db: AsyncSession, token: str, response: Response) -> None:
    await db.execute(delete(Session).where(Session.id == hash_token(token)))
    await db.commit()
    response.delete_cookie(SESSION_COOKIE, path="/")

async def current_user(request: Request,
                       db: AsyncSession = Depends(get_db)) -> User | None:
    """The signed-in user, or None. Never raises -- use require_user for that."""
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    session = await db.get(Session, hash_token(token))
    if not session:
        return None
    if not session.alive:
        await db.delete(session)
        await db.commit()
        return None
    return await db.get(User, session.user_id)

async def require_user(user: User | None = Depends(current_user)) -> User:
    """Every reader and library endpoint depends on this."""
    if user is None:
        raise HTTPException(status_code=401, detail="Sign in to continue.")
    return user

async def require_verified(user: User = Depends(require_user)) -> User:
    """Stricter gate for anything that spends the user's money.

    Verification is not cosmetic here: the account-linking rule refuses to attach
    a Google identity to an unverified account, so an unverified account that
    could still upload would be a half-usable dead end.
    """
    if not user.email_verified:
        raise HTTPException(status_code=403,
                            detail="Verify your email address to continue.")
    return user

"""Signup, login, logout, verification, and password reset."""

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import mailer
from app.auth.google import configured as google_configured
from app.auth.security import (
    current_user,
    hash_password,
    issue_session,
    needs_rehash,
    require_user,
    require_verified,
    revoke_session,
    verify_password,
)
from app.config import PUBLIC_BASE_URL, SESSION_COOKIE
from app.db import get_db
from app.models import Credential, Identity, Session, User

router = APIRouter(prefix="/api/auth", tags=["auth"])

class SignupIn(BaseModel):
    email: EmailStr

    password: str = Field(min_length=10, max_length=200)

class LoginIn(BaseModel):
    email: EmailStr
    password: str

class TokenIn(BaseModel):
    token: str


class ResetRequestIn(BaseModel):
    email: EmailStr

class ResetIn(BaseModel):
    token: str
    password: str = Field(min_length=10, max_length=200)

class PasswordSetIn(BaseModel):
    current_password: str | None = None
    new_password: str = Field(min_length=10, max_length=200)

def _origin(request: Request) -> str:
    """Where an emailed link should point.

    PUBLIC_BASE_URL when set. Only otherwise the request's own origin, which is
    derived from the Host header and therefore attacker-controlled: without the
    override, a reset requested with a forged Host sends the real user a real
    email whose token points at the attacker.
    """
    return PUBLIC_BASE_URL or str(request.base_url).rstrip("/")

async def _public(db: AsyncSession, user: User) -> dict:
    providers = {
        c.provider: c.key_hint
        for c in (await db.scalars(
            select(Credential).where(Credential.user_id == user.id))).all()
    }
    identities = [
        i.provider for i in (await db.scalars(
            select(Identity).where(Identity.user_id == user.id))).all()
    ]
    return {
        "id": user.id,
        "email": user.email,
        "email_verified": user.email_verified,
        "has_password": bool(user.password_hash),
        "identities": identities,
        "text_provider": user.text_provider,
        "text_model": user.text_model,
        "keys": providers,

        "ready": "sarvam" in providers and user.email_verified,
    }

@router.post("/signup")
async def signup(body: SignupIn, request: Request, response: Response,
                 db: AsyncSession = Depends(get_db)):
    email = body.email.lower()
    if await db.scalar(select(User).where(User.email == email)):
        raise HTTPException(status_code=409,
                            detail="An account already exists for that address.")
    user = User(email=email, password_hash=hash_password(body.password),
                email_verified=False)
    db.add(user)
    try:
        await db.commit()
    except IntegrityError:
        # argon2id runs between the check above and this commit, which is a wide
        # window for a second signup on the same address to slip through. The
        # unique index is the real guard; this turns its 500 into the 409 the
        # check was already trying to return.
        await db.rollback()
        raise HTTPException(status_code=409,
                            detail="An account already exists for that address.")

    token = await mailer.issue_token(db, user.id, "verify")
    await mailer.send_verification(email, f"{_origin(request)}/verify?token={token}")
    await issue_session(db, user, response)
    return await _public(db, user)

@router.post("/login")
async def login(body: LoginIn, response: Response,
                db: AsyncSession = Depends(get_db)):
    user = await db.scalar(select(User).where(User.email == body.email.lower()))

    if not user or not verify_password(user.password_hash, body.password):
        raise HTTPException(status_code=401, detail="Email or password is incorrect.")

    if user.password_hash and needs_rehash(user.password_hash):
        user.password_hash = hash_password(body.password)
        await db.commit()
    await issue_session(db, user, response)
    return await _public(db, user)

@router.post("/logout")
async def logout(request: Request, response: Response,
                 db: AsyncSession = Depends(get_db)):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        await revoke_session(db, token, response)
    return {"ok": True}

@router.get("/me")
async def me(user: User | None = Depends(current_user),
             db: AsyncSession = Depends(get_db)):
    if user is None:
        return {"authenticated": False, "google_enabled": google_configured()}
    return {"authenticated": True, "google_enabled": google_configured(),
            **await _public(db, user)}

@router.post("/verify/resend")
async def resend_verification(request: Request, user: User = Depends(require_user),
                              db: AsyncSession = Depends(get_db)):
    if user.email_verified:
        return {"ok": True, "already": True}
    token = await mailer.issue_token(db, user.id, "verify")
    await mailer.send_verification(user.email, f"{_origin(request)}/verify?token={token}")
    return {"ok": True}

@router.post("/verify")
async def verify(body: TokenIn, db: AsyncSession = Depends(get_db)):
    """Confirm an address.

    Clicking the link proves control of the inbox, and nothing else. Someone
    could have registered this address without owning it, so every existing
    session on the account is revoked: whoever clicked is the owner, and anyone
    else already signed in is not.
    """
    user_id = await mailer.consume_token(db, body.token, "verify")
    if not user_id:
        raise HTTPException(status_code=400,
                            detail="That verification link is invalid or has expired.")
    user = await db.get(User, user_id)
    user.email_verified = True
    await db.execute(delete(Session).where(Session.user_id == user.id))
    await db.commit()
    return {"ok": True}

@router.post("/reset/request")
async def request_reset(body: ResetRequestIn, request: Request,
                        db: AsyncSession = Depends(get_db)):
    user = await db.scalar(select(User).where(User.email == body.email.lower()))

    if user and user.password_hash:
        token = await mailer.issue_token(db, user.id, "reset", hours=1)
        await mailer.send_reset(user.email, f"{_origin(request)}/reset?token={token}")

    return {"ok": True}

@router.post("/reset")
async def do_reset(body: ResetIn, db: AsyncSession = Depends(get_db)):
    user_id = await mailer.consume_token(db, body.token, "reset")
    if not user_id:
        raise HTTPException(status_code=400, detail="That reset link is invalid or has expired.")
    user = await db.get(User, user_id)
    user.password_hash = hash_password(body.password)
    user.email_verified = True
    # Resetting a password is what someone does when they believe they are
    # compromised. Leaving the attacker's session alive makes it theatre.
    await db.execute(delete(Session).where(Session.user_id == user.id))
    await db.commit()
    return {"ok": True}

@router.post("/password")
async def set_password(body: PasswordSetIn, request: Request, response: Response,
                       user: User = Depends(require_verified),
                       db: AsyncSession = Depends(get_db)):
    """Change a password, or set the first one on a Google-only account.

    require_verified, not require_user: setting a first password on a
    Google-only account creates a second, permanent way in, so it needs at
    least as much proof as uploading a paper does.
    """
    if user.password_hash:
        if not body.current_password or not verify_password(user.password_hash,
                                                            body.current_password):
            raise HTTPException(status_code=401, detail="Current password is incorrect.")
    user.password_hash = hash_password(body.new_password)
    # Every other session goes, including one a leaked cookie was holding open.
    # This one is reissued below so the caller is not signed out of their own
    # password change.
    await db.execute(delete(Session).where(Session.user_id == user.id))
    await db.commit()
    await issue_session(db, user, response)
    return {"ok": True}

@router.delete("/identities/{provider}")
async def unlink(provider: str, user: User = Depends(require_user),
                 db: AsyncSession = Depends(get_db)):
    """Detach an OAuth provider.

    The guard is the whole point: unlinking the only way into an account would
    lock the owner out permanently, with no support desk to call.
    """
    identity = await db.scalar(
        select(Identity).where(Identity.user_id == user.id,
                               Identity.provider == provider))
    if not identity:
        raise HTTPException(status_code=404, detail="That account is not linked.")
    remaining = (await db.scalars(
        select(Identity).where(Identity.user_id == user.id))).all()
    if len(remaining) <= 1 and not user.password_hash:
        raise HTTPException(
            status_code=400,
            detail="Set a password first — this is the only way into your account.",
        )
    await db.delete(identity)
    await db.commit()
    return {"ok": True}

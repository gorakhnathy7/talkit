"""Credential storage and the provider choice.

Two rules hold everywhere in this file:

  A stored key is never returned. Not to the owner, not in an error message, not
  in a log line. The UI shows the last four characters and nothing else.

  A key is proved before it is stored. Validating at save time turns "your key is
  wrong" into a message on the settings page instead of a failure three minutes
  into cleaning a paper, by which time the user has no idea what went wrong.
"""

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import require_user, require_verified, verify_password
from app.config import (CLAUDE_MODELS, CLAUDE_MODEL_DEFAULT, SARVAM_CHAT_MODEL,
                        SESSION_COOKIE)
from app.crypto import encrypt_key, key_hint
from app.db import get_db
from app.models import Credential, User, utcnow
from app.providers import TEXT_PROVIDERS, text_provider
from app.speech import validate_sarvam_key

router = APIRouter(prefix="/api/settings", tags=["settings"])

class KeyIn(BaseModel):
    provider: str
    api_key: str = Field(min_length=8, max_length=500)

class ProviderIn(BaseModel):
    text_provider: str
    text_model: str | None = None

class DeleteAccountIn(BaseModel):
    password: str | None = None
    email: str | None = None

@router.get("")
async def read_settings(user: User = Depends(require_user),
                        db: AsyncSession = Depends(get_db)):
    rows = (await db.scalars(
        select(Credential).where(Credential.user_id == user.id))).all()
    return {
        "text_provider": user.text_provider,
        "text_model": user.text_model or (
            CLAUDE_MODEL_DEFAULT if user.text_provider == "claude" else SARVAM_CHAT_MODEL),
        "keys": [
            {"provider": r.provider, "hint": r.key_hint,
             "updated_at": r.updated_at.isoformat()}
            for r in rows
        ],
        "available": {
            "providers": list(TEXT_PROVIDERS),
            "claude_models": CLAUDE_MODELS,
            "sarvam_model": SARVAM_CHAT_MODEL,
        },
    }

@router.put("/keys")
async def save_key(body: KeyIn, user: User = Depends(require_verified),
                   db: AsyncSession = Depends(get_db)):
    provider = body.provider.lower()
    if provider not in ("sarvam", "claude"):
        raise HTTPException(status_code=400, detail="Unknown provider.")
    api_key = body.api_key.strip()

    if provider == "sarvam":
        ok, message = await validate_sarvam_key(api_key)
    else:
        ok, message = await text_provider(
            "claude", api_key, user.text_model or CLAUDE_MODEL_DEFAULT).validate()
    if not ok:
        raise HTTPException(status_code=400, detail=message)

    row = await db.scalar(
        select(Credential).where(Credential.user_id == user.id,
                                 Credential.provider == provider))
    if row:
        row.encrypted_key = encrypt_key(api_key)
        row.key_hint = key_hint(api_key)
        row.updated_at = utcnow()
    else:
        db.add(Credential(user_id=user.id, provider=provider,
                          encrypted_key=encrypt_key(api_key),
                          key_hint=key_hint(api_key)))
    await db.commit()
    return {"ok": True, "provider": provider, "hint": key_hint(api_key),
            "message": message}

@router.delete("/keys/{provider}")
async def delete_key(provider: str, user: User = Depends(require_user),
                     db: AsyncSession = Depends(get_db)):
    row = await db.scalar(
        select(Credential).where(Credential.user_id == user.id,
                                 Credential.provider == provider.lower()))
    if not row:
        raise HTTPException(status_code=404, detail="No key stored for that provider.")
    await db.delete(row)

    if user.text_provider == provider.lower():
        user.text_provider = "sarvam"
        user.text_model = None
    await db.commit()
    return {"ok": True}

@router.put("/provider")
async def set_provider(body: ProviderIn, user: User = Depends(require_user),
                       db: AsyncSession = Depends(get_db)):
    provider = body.text_provider.lower()
    if provider not in TEXT_PROVIDERS:
        raise HTTPException(status_code=400, detail="Unknown provider.")
    if provider == "claude" and body.text_model and body.text_model not in CLAUDE_MODELS:
        raise HTTPException(status_code=400, detail="Unknown Claude model.")

    has_key = await db.scalar(
        select(Credential).where(Credential.user_id == user.id,
                                 Credential.provider == provider))
    if not has_key:
        raise HTTPException(status_code=400,
                            detail=f"Add a {provider} API key before selecting it.")
    user.text_provider = provider
    user.text_model = body.text_model if provider == "claude" else None
    await db.commit()
    return {"ok": True, "text_provider": user.text_provider,
            "text_model": user.text_model}


@router.delete("/account", status_code=204)
async def delete_account(body: DeleteAccountIn, response: Response,
                         user: User = Depends(require_user),
                         db: AsyncSession = Depends(get_db)):
    """Delete the account and everything attached to it. Irreversible.

    Holding the session is not enough. An unattended browser is the ordinary
    case, and the damage here cannot be undone -- so the caller proves it is the
    account holder: the password, or for an account that has none, the email
    address typed out. Neither is something a borrowed session supplies.

    The rows go with one DELETE. Every table that references a user declares
    ON DELETE CASCADE, so the database removes sessions, identities, keys,
    documents, batches, passages, progress and tokens itself -- one statement in
    one transaction, rather than an ordering this function would have to get
    right and keep right.
    """
    if user.password_hash:
        if not verify_password(user.password_hash, body.password or ""):
            raise HTTPException(status_code=403,
                                detail="That password is not correct.")
    elif (body.email or "").strip().lower() != user.email.lower():
        raise HTTPException(
            status_code=403,
            detail="Type your email address exactly to confirm.")

    await db.execute(delete(User).where(User.id == user.id))
    await db.commit()
    response.delete_cookie(SESSION_COOKIE, path="/")

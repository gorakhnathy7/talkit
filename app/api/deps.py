"""Turning a signed-in user into the credentials and provider their request needs.

Keys are decrypted here, per request, and never held anywhere longer than the
call that uses them. There is no per-user provider cache on purpose: a cache
keyed carelessly is exactly how one account ends up spending another's key.
"""

from fastapi import Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import require_user, require_verified
from app.crypto import decrypt_key
from app.db import get_db
from app.models import Credential, Document, User
from app.providers import TextProvider, text_provider

async def _key_for(db: AsyncSession, user: User, provider: str) -> str | None:
    row = await db.scalar(
        select(Credential).where(Credential.user_id == user.id,
                                 Credential.provider == provider))
    if row is None:
        return None
    try:
        return decrypt_key(row.encrypted_key)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc))

async def sarvam_key(user: User = Depends(require_verified),
                     db: AsyncSession = Depends(get_db)) -> str:
    """The Sarvam key, required for anything that speaks or listens."""
    key = await _key_for(db, user, "sarvam")
    if not key:
        raise HTTPException(
            status_code=409,
            detail="Add your Sarvam API key in settings before listening to a paper.",
        )
    return key

async def user_text_provider(user: User = Depends(require_verified),
                             db: AsyncSession = Depends(get_db)) -> TextProvider:
    """The text model this user chose, loaded with their own key.

    Falls back to Sarvam when Claude is selected but its key has gone missing --
    the paper still gets read, which is better than refusing the upload over a
    setting the user may have forgotten they changed.
    """
    chosen = user.text_provider or "sarvam"
    key = await _key_for(db, user, chosen)
    if not key and chosen != "sarvam":
        key = await _key_for(db, user, "sarvam")
        chosen = "sarvam"
    if not key:
        raise HTTPException(
            status_code=409,
            detail="Add your Sarvam API key in settings before uploading a paper.",
        )
    return text_provider(chosen, key, user.text_model)


async def owned_document(doc_id: str, user: User = Depends(require_user),
                         db: AsyncSession = Depends(get_db)) -> Document:
    """A document belonging to the caller, or 404.

    404 rather than 403: confirming that another account's document exists is
    itself a leak. One copy, because an invariant that lives in two places is
    not an invariant.
    """
    doc = await db.get(Document, doc_id)
    if doc is None or doc.user_id != user.id:
        raise HTTPException(status_code=404,
                            detail="That paper is not in your library.")
    return doc

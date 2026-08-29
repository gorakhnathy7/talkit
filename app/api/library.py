"""The library: the papers a user owns, and where they stopped in each.

This is the phase that makes accounts worth having. A paper takes forty minutes
to listen to; without persisted progress, closing the tab means starting over,
and the whole product is a one-session toy.
"""

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import owned_document
from app.auth.security import require_user
from app.config import LANG_TTS_CODE
from app.db import get_db
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.models import Batch, Document, Passage, Progress, User, utcnow

router = APIRouter(prefix="/api/documents", tags=["library"])

class ProgressIn(BaseModel):
    passage_idx: int
    audio_offset: float = 0.0

@router.get("")
async def list_papers(user: User = Depends(require_user),
                      db: AsyncSession = Depends(get_db)):
    """Every paper this user owns, newest first, with its resume point.

    One grouped query for the counts and one for progress, rather than a count
    per document -- a library of thirty papers should not cost sixty round trips.
    """
    docs = (await db.scalars(
        select(Document).where(Document.user_id == user.id)
        .order_by(Document.created_at.desc()))).all()
    if not docs:
        return {"papers": []}

    ids = [d.id for d in docs]

    batch_total = dict((await db.execute(
        select(Batch.document_id, func.count(Batch.id))
        .where(Batch.document_id.in_(ids)).group_by(Batch.document_id))).all())
    batch_done = dict((await db.execute(
        select(Batch.document_id, func.count(Batch.id))
        .where(Batch.document_id.in_(ids), Batch.done.is_(True))
        .group_by(Batch.document_id))).all())
    counts = dict((await db.execute(
        select(Passage.document_id, func.count(Passage.id))
        .where(Passage.document_id.in_(ids))
        .group_by(Passage.document_id))).all())
    progress = {
        p.document_id: p for p in (await db.scalars(
            select(Progress).where(Progress.user_id == user.id,
                                   Progress.document_id.in_(ids)))).all()
    }

    papers = []
    for d in docs:
        p = progress.get(d.id)
        total = counts.get(d.id, 0)
        papers.append({
            "doc_id": d.id,
            "title": d.title,
            "status": d.status,
            "error": d.error,
            "done": batch_done.get(d.id, 0),
            "batches": batch_total.get(d.id, 0),
            "lang": d.lang,
            "cleaned_with": d.cleaned_with,
            "count": total,
            "created_at": d.created_at.isoformat(),
            "passage_idx": p.passage_idx if p else 0,
            "audio_offset": p.audio_offset if p else 0.0,

            "resumable": bool(p and p.passage_idx > 0),
            "finished": bool(p and total and p.passage_idx >= total - 1),
        })
    return {"papers": papers}

@router.get("/{doc_id}")
async def open_paper(doc_id: str, user: User = Depends(require_user),
                     db: AsyncSession = Depends(get_db)):
    """Everything the reader needs to start playing, in one request."""
    doc = await owned_document(doc_id, user, db)
    passages = (await db.scalars(
        select(Passage).where(Passage.document_id == doc.id)
        .order_by(Passage.idx))).all()
    p = await db.scalar(
        select(Progress).where(Progress.user_id == user.id,
                               Progress.document_id == doc.id))
    return {
        "doc_id": doc.id,
        "title": doc.title,

        "status": doc.status,
        "error": doc.error,
        "lang": doc.lang,
        "tts_language": LANG_TTS_CODE.get(doc.lang, LANG_TTS_CODE["en"]),
        "cleaned_with": doc.cleaned_with,
        "chunks": [x.text for x in passages],
        "count": len(passages),
        "passage_idx": p.passage_idx if p else 0,
        "audio_offset": p.audio_offset if p else 0.0,
    }

@router.put("/{doc_id}/progress")
async def save_progress(doc_id: str, body: ProgressIn,
                        user: User = Depends(require_user),
                        db: AsyncSession = Depends(get_db)):
    """Record the resume cursor.

    Called as narration advances, so it must be cheap and must never fail loudly
    -- a dropped progress write should cost the listener a paragraph, not an
    error banner mid-sentence.
    """
    doc = await owned_document(doc_id, user, db)
    total = await db.scalar(
        select(func.count(Passage.id)).where(Passage.document_id == doc.id))
    idx = max(0, min(body.passage_idx, max(total - 1, 0)))

    # ON CONFLICT, not select-then-insert: the reader writes progress at every
    # passage boundary and again on visibilitychange, so concurrent writes for
    # one (user, document) are routine and a lost race would be a 500.
    await db.execute(
        pg_insert(Progress)
        .values(user_id=user.id, document_id=doc.id,
                passage_idx=idx, audio_offset=body.audio_offset)
        .on_conflict_do_update(
            index_elements=["user_id", "document_id"],
            set_={"passage_idx": idx,
                  "audio_offset": body.audio_offset,
                  "updated_at": utcnow()}))
    await db.commit()
    return {"ok": True}


@router.delete("/{doc_id}")
async def delete_paper(doc_id: str, user: User = Depends(require_user),
                       db: AsyncSession = Depends(get_db)):
    """Delete a paper and everything hanging off it.

    Batches and passages go by database cascade; progress is deleted here
    because it is keyed on the user as well as the document.
    """
    doc = await owned_document(doc_id, user, db)
    await db.execute(delete(Progress).where(Progress.document_id == doc.id))
    await db.delete(doc)
    await db.commit()
    return {"ok": True}

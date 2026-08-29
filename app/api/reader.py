"""Upload, narrate, listen, answer. The four endpoints the reader runs on."""

import hashlib
import re

from fastapi import (APIRouter, Depends, File, Form, HTTPException, Request,
                     Response, UploadFile)
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import owned_document, sarvam_key, user_text_provider
from app.auth.security import require_verified
from app.config import (ANSWER_MAX_TOKENS, LANG_TTS_CODE, MAX_DOC_CHARS,
                        MAX_UPLOAD_BYTES)
from app.db import get_db
from app.models import Batch, Document, Passage, User
from app.pdf import extract_pdf, strip_back_matter
from app.text import batch_text
from app.worker import progress, wake
from app.prompts import answer_system
from app.providers import TextProvider
from app.speech import synthesize, transcribe
from app.telemetry import tracer
from opentelemetry import trace

router = APIRouter(prefix="/api", tags=["reader"])

class TTSIn(BaseModel):
    text: str
    pace: float = 1.0
    language_code: str | None = None

class AskIn(BaseModel):
    doc_id: str
    question: str
    chunk_index: int = 0
    history: list[dict] = []

@router.post("/documents", status_code=202)
async def upload(request: Request, file: UploadFile = File(...),
                 clean: str = Form("true"),
                 lang: str = Form("en"),
                 user: User = Depends(require_verified),
                 provider: TextProvider = Depends(user_text_provider),
                 db: AsyncSession = Depends(get_db)):
    """Accept a PDF and queue it. Returns immediately; a worker does the work.

    Cleaning takes minutes, which is longer than any proxy in front of this will
    hold a connection open. Everything here is fast: read, extract, split, write.

    `clean` and `lang` arrive as strings because multipart form data has no
    types. The provider dependency is not used to clean, only to size the
    batches -- and to fail here rather than in the worker if no key is stored.
    """
    declared = request.headers.get("content-length")
    if declared and int(declared) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413,
                            detail=f"That file is larger than "
                                   f"{MAX_UPLOAD_BYTES // (1024 * 1024)} MB.")
    # Read one byte past the cap so a missing or lying Content-Length is caught
    # too, without pulling an unbounded body into memory.
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413,
                            detail=f"That file is larger than "
                                   f"{MAX_UPLOAD_BYTES // (1024 * 1024)} MB.")
    if not data:
        raise HTTPException(status_code=400, detail="That file came through empty.")

    lang = lang.lower() if lang.lower() in LANG_TTS_CODE else "en"
    do_clean = clean.lower() == "true"

    digest = hashlib.sha256(data).hexdigest()

    existing = await db.scalar(select(Document).where(
        Document.user_id == user.id, Document.content_hash == digest,
        Document.lang == lang, Document.clean == do_clean,
        Document.status != "failed"))
    if existing:
        done, total = await progress(db, existing.id)
        return {"doc_id": existing.id, "status": existing.status,
                "done": done, "total": total, "duplicate": True}

    try:
        with tracer.start_as_current_span("pdf.extract") as extract_span:
            extract_span.set_attribute("pdf.bytes", len(data))
            title, raw = extract_pdf(data)
            extract_span.set_attribute("pdf.extracted_chars", len(raw))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Could not read that PDF: {exc}")

    raw = strip_back_matter(raw)[:MAX_DOC_CHARS]

    if len(raw.strip()) < 200:
        raise HTTPException(status_code=400,
                            detail="No text layer found. This looks like a scanned PDF.")

    parts = batch_text(raw, provider.batch_chars_for(lang))
    doc = Document(user_id=user.id, title=title, raw_text=raw, lang=lang,
                   status="pending", content_hash=digest, clean=do_clean)
    db.add(doc)
    await db.flush()
    db.add_all([Batch(document_id=doc.id, idx=i, raw_text=part)
                for i, part in enumerate(parts)])
    await db.commit()
    # After the commit, so the worker cannot look before there is anything to
    # find. It is in this process, so this is a flag rather than a message.
    wake()

    trace.get_current_span().set_attributes({
        "upload.lang": lang, "upload.clean": do_clean,
        "upload.batches": len(parts), "upload.doc_chars": len(raw),
    })
    return {"doc_id": doc.id, "status": "pending", "done": 0,
            "total": len(parts), "duplicate": False}

@router.get("/documents/{doc_id}/status")
async def upload_status(doc_id: str, user: User = Depends(require_verified),
                        db: AsyncSession = Depends(get_db)):
    """What the browser polls while a paper is being prepared."""
    doc = await owned_document(doc_id, user, db)
    done, total = await progress(db, doc.id)
    return {"doc_id": doc.id, "title": doc.title, "status": doc.status,
            "done": done, "total": total, "error": doc.error}

@router.post("/tts")
async def tts(body: TTSIn, key: str = Depends(sarvam_key)):
    """A proxy that exists so the browser never holds a billable API key."""
    wav = await synthesize(key, body.text, body.pace, body.language_code)

    return Response(content=wav, media_type="audio/wav")

@router.post("/stt")
async def stt(audio: UploadFile = File(...), key: str = Depends(sarvam_key)):
    return await transcribe(key, await audio.read())

@router.post("/ask")
async def ask(body: AskIn, user: User = Depends(require_verified),
              provider: TextProvider = Depends(user_text_provider),
              db: AsyncSession = Depends(get_db)):
    doc = await owned_document(body.doc_id, user, db)
    if not body.question.strip():
        raise HTTPException(status_code=400, detail="No question to answer.")

    passages = (await db.scalars(
        select(Passage).where(Passage.document_id == doc.id).order_by(Passage.idx)
    )).all()
    if not passages:
        raise HTTPException(status_code=404, detail="That paper has no passages.")

    idx = max(0, min(body.chunk_index, len(passages) - 1))
    passage = passages[idx].text
    trace.get_current_span().set_attributes({
        "ask.provider": provider.label,
        "ask.model": provider.model,
        "ask.question_chars": len(body.question),
        "ask.passage_idx": idx,
        "ask.passages": len(passages),
        "ask.history_turns": len(body.history),
    })

    messages = [
        {"role": "user",
         "content": f"FULL PAPER:\n{doc.raw_text}\n\nCURRENT PASSAGE:\n{passage}"},
        {"role": "assistant",
         "content": "Understood. I have the paper and I know where the listener is."},
    ]

    for turn in body.history[-6:]:
        role = "user" if turn.get("role") == "user" else "assistant"
        messages.append({"role": role, "content": str(turn.get("content", ""))[:1500]})
    messages.append({"role": "user", "content": body.question.strip()})

    answer = await provider.converse(answer_system(doc.lang), messages,
                                     max_tokens=ANSWER_MAX_TOKENS)

    answer = re.sub(r"[*_#`]+", "", answer).strip()

    def flat(s: str) -> str:
        return re.sub(r"[^a-z0-9 ]", "", s.lower()).strip()

    lines = [ln for ln in answer.splitlines() if ln.strip()]

    if len(lines) > 1 and flat(lines[0]) == flat(body.question):
        lines = lines[1:]

    return {"answer": " ".join(ln.strip() for ln in lines).strip()}

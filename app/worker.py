"""Background cleaning.

Upload writes a document and its batches and returns immediately; this claims
that work and finishes it. Two properties follow from keeping the queue in
Postgres rather than in the web process:

  a restart resumes -- claimed work whose lease expired is picked up again, and
  batches already cleaned are not paid for twice;

  progress is real -- the count the browser polls is rows in the database, not
  an animation.

Runnable standalone (`python -m app.worker`) as well as in-process, so moving
it onto its own machine is a deployment change rather than a code change.
"""

import logging

import asyncio
from datetime import timedelta

import httpx
from opentelemetry import trace
from sqlalchemy import func, or_, select, update

from app.cleaning import clean_one
from app.config import CLEAN_CONCURRENCY, CLEAN_TIMEOUT
from app.crypto import decrypt_key
from app.db import SessionLocal
from app.models import Batch, Credential, Document, Passage, User, utcnow
from app.prompts import clean_system
from app.providers import text_provider
from app.telemetry import tracer
from app.text import strip_citation_markers, to_chunks

log = logging.getLogger("talkit.worker")

LEASE = timedelta(minutes=10)
MAX_ATTEMPTS = 3
BACKOFF = timedelta(seconds=30)

# How long an idle worker waits before asking again. It starts short and
# doubles, because the reasons to ask at all are rare: a lease that expired
# because a worker died, a retry whose backoff has elapsed, or an upload
# accepted by a different process. An upload accepted by *this* process does
# not wait for any of this -- it says so directly, below.
#
# The ceiling is what lets a managed database scale to zero. A fixed two-second
# poll is a query every two seconds forever, which reads as continuous load and
# bills as continuous compute for a service nobody is using.
IDLE_SLEEP = 2.0
MAX_IDLE_SLEEP = 900.0

_wake: asyncio.Event | None = None

def _arm() -> asyncio.Event:
    """Create the wake flag inside the loop that is going to wait on it.

    An asyncio.Event binds to the first loop that awaits it and refuses every
    other one, so a module-level Event built at import time is a latent
    "bound to a different event loop" -- fine under one uvicorn worker, an
    error the first time anything runs the loop differently.
    """
    global _wake
    _wake = asyncio.Event()
    return _wake

def wake() -> None:
    """Tell an in-process worker that something was just queued.

    A no-op when no worker is running here: that deployment falls back to
    polling, which is what the ceiling above is sized for.
    """
    if _wake is not None:
        _wake.set()

async def _provider_for(db, user: User):
    chosen = user.text_provider or "sarvam"
    row = await db.scalar(select(Credential).where(
        Credential.user_id == user.id, Credential.provider == chosen))
    if row is None and chosen != "sarvam":
        chosen = "sarvam"
        row = await db.scalar(select(Credential).where(
            Credential.user_id == user.id, Credential.provider == "sarvam"))
    if row is None:
        raise RuntimeError("No API key is stored for this account.")
    return text_provider(chosen, decrypt_key(row.encrypted_key), user.text_model)

async def claim(db) -> Document | None:
    """Take one document, or return None.

    FOR UPDATE SKIP LOCKED is what makes several workers safe: each takes a
    different row instead of blocking on the same one.
    """
    now = utcnow()
    doc = await db.scalar(
        select(Document)
        .where(Document.status == "pending",
               or_(Document.lease_until.is_(None), Document.lease_until <= now))
        .order_by(Document.created_at)
        .limit(1)
        .with_for_update(skip_locked=True))
    if doc is None:
        doc = await db.scalar(
            select(Document)
            .where(Document.status == "running", Document.lease_until < now)
            .order_by(Document.created_at)
            .limit(1)
            .with_for_update(skip_locked=True))
    if doc is None:
        return None
    doc.status = "running"
    doc.attempts += 1
    doc.lease_until = now + LEASE
    await db.commit()
    return doc

async def renew(doc_id: str) -> None:
    async with SessionLocal() as db:
        await db.execute(update(Document).where(Document.id == doc_id)
                         .values(lease_until=utcnow() + LEASE))
        await db.commit()


async def process(db, doc: Document) -> None:
    with tracer.start_as_current_span("clean.document") as span:
        span.set_attributes({"doc.id": doc.id, "clean.lang": doc.lang,
                             "doc.attempt": doc.attempts})
        user = await db.get(User, doc.user_id)
        provider = await _provider_for(db, user)
        span.set_attributes({"clean.provider": provider.label,
                             "clean.model": provider.model})

        log.info("claimed %s (%s, attempt %d)", doc.id, doc.lang, doc.attempts)
        pending = (await db.scalars(
            select(Batch).where(Batch.document_id == doc.id, Batch.done.is_(False))
            .order_by(Batch.idx))).all()
        span.set_attribute("clean.batches_remaining", len(pending))

        if doc.clean and pending:
            system_prompt = clean_system(doc.lang)
            sem = asyncio.Semaphore(CLEAN_CONCURRENCY)
            async with httpx.AsyncClient(timeout=CLEAN_TIMEOUT) as client:
                async def run(batch_id: str, raw: str) -> None:
                    text, fell_back = await clean_one(
                        provider, system_prompt, raw, client, sem)
                    async with SessionLocal() as own:
                        await own.execute(update(Batch).where(Batch.id == batch_id)
                                          .values(cleaned_text=text, done=True,
                                                  fell_back=fell_back))
                        await own.commit()
                    await renew(doc.id)

                await asyncio.gather(*[run(b.id, b.raw_text) for b in pending])
        elif not doc.clean:
            await db.execute(update(Batch).where(Batch.document_id == doc.id)
                             .values(cleaned_text=Batch.raw_text, done=True))
            await db.commit()

        rows = (await db.scalars(select(Batch).where(Batch.document_id == doc.id)
                                 .order_by(Batch.idx))).all()
        script = "\n\n".join(b.cleaned_text or b.raw_text for b in rows)

        passages = to_chunks(strip_citation_markers(script))
        if not passages:
            raise RuntimeError("Nothing readable came out of that PDF.")

        db.add_all([Passage(document_id=doc.id, idx=i, text=t)
                    for i, t in enumerate(passages)])
        # Guarded on status: a worker whose lease expired mid-job must not
        # overwrite the result of the worker that reclaimed it.
        result = await db.execute(
            update(Document)
            .where(Document.id == doc.id, Document.status == "running")
            .values(cleaned_with=provider.label, status="ready", lease_until=None))
        if result.rowcount == 0:
            await db.rollback()
            log.warning("%s was finished by another worker; discarding", doc.id)
            return
        await db.commit()
        log.info("%s ready: %d passages, %d fell back", doc.id, len(passages),
                 sum(1 for b in rows if b.fell_back))
        span.set_attributes({"clean.passages": len(passages),
                             "clean.fallbacks": sum(1 for b in rows if b.fell_back)})

async def tick() -> bool:
    """One claim-and-process cycle. True if work was done."""
    async with SessionLocal() as db:
        doc = await claim(db)
        if doc is None:
            return False
        # Read before process(): a rollback expires every attribute on doc, and
        # touching one afterwards raises MissingGreenlet inside the handler that
        # is supposed to record the failure.
        doc_id, attempts = doc.id, doc.attempts
        try:
            await process(db, doc)
        except Exception as exc:
            await db.rollback()

            terminal = attempts >= MAX_ATTEMPTS
            # Backoff on requeue, so a deterministic failure does not burn all
            # three attempts inside one second.
            retry_at = None if terminal else utcnow() + BACKOFF * attempts
            await db.execute(update(Document).where(Document.id == doc_id).values(
                status="failed" if terminal else "pending",
                lease_until=retry_at,
                error=f"{type(exc).__name__}: {exc}"[:500]))
            await db.commit()
            trace.get_current_span().record_exception(exc)
            log.error("document %s attempt %d failed: %s", doc_id, attempts, exc)
        return True

async def _wait_for_work(seconds: float) -> bool:
    """Sleep, unless something is queued first. True if woken early."""
    if _wake is None:
        await asyncio.sleep(seconds)
        return False
    try:
        await asyncio.wait_for(_wake.wait(), timeout=seconds)
        return True
    except asyncio.TimeoutError:
        return False

async def run_forever() -> None:
    _arm()
    idle = IDLE_SLEEP
    while True:
        try:
            # Cleared before the claim, not after: an upload that commits while
            # tick() is mid-query would otherwise set a flag this then wipes,
            # and the document would wait out the whole backoff.
            _wake.clear()
            if await tick():
                idle = IDLE_SLEEP
                continue
            idle = IDLE_SLEEP if await _wait_for_work(idle) \
                else min(idle * 2, MAX_IDLE_SLEEP)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error("loop error: %s", exc)
            await asyncio.sleep(IDLE_SLEEP)

async def progress(db, doc_id: str) -> tuple[int, int]:
    total = await db.scalar(select(func.count()).select_from(Batch)
                            .where(Batch.document_id == doc_id)) or 0
    done = await db.scalar(select(func.count()).select_from(Batch)
                           .where(Batch.document_id == doc_id,
                                  Batch.done.is_(True))) or 0
    return done, total

if __name__ == "__main__":
    # Standalone, nothing else installs the log handler or the exporters.
    from app import telemetry

    telemetry.setup()
    asyncio.run(run_forever())

"""Turning extracted PDF text into an ordered list of narration passages."""

import asyncio
import logging
import time

import httpx

from app.config import (
    CLEAN_MAX_SPLITS,
    CLEAN_MAX_TOKENS,
    CLEAN_MIN_SPLIT_CHARS,
    CLEAN_RETRIES,
)
from app.providers import ChatBudgetExceeded, TextProvider
from app.telemetry import tracer
from app.text import split_half

log = logging.getLogger("talkit.cleaning")

async def clean_one(provider: TextProvider, system_prompt: str, part: str,
                     client: httpx.AsyncClient, sem: asyncio.Semaphore,
                     depth: int = 0) -> tuple[str, bool]:
    """Clean one batch. Returns the text and whether it fell back to raw.

    A stalled connection is retried unchanged; an overrun batch is halved,
    because retrying it identically would fail identically; anything else keeps
    the raw text rather than losing a paragraph of somebody's paper.
    """
    batch_span = tracer.start_span("clean.batch")
    batch_span.set_attributes({"clean.batch.chars": len(part),
                               "clean.batch.depth": depth})

    started = time.monotonic()
    log.info("batch start: %d chars, depth %d", len(part), depth)
    try:
        for attempt in range(CLEAN_RETRIES + 1):
            try:
                async with sem:
                    cleaned = await provider.complete(
                        system_prompt, part, max_tokens=CLEAN_MAX_TOKENS,
                        client=client)
                batch_span.set_attribute("clean.batch.outcome", "ok")
                log.info("batch done: %d chars in %.0fs",
                         len(part), time.monotonic() - started)
                return cleaned, False
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                if attempt == CLEAN_RETRIES:
                    raise
                batch_span.add_event("retry", {"error": type(exc).__name__})
                log.warning("batch retry after %s (%d chars, %.0fs)",
                            type(exc).__name__, len(part),
                            time.monotonic() - started)
    except ChatBudgetExceeded:
        if depth < CLEAN_MAX_SPLITS and len(part) > CLEAN_MIN_SPLIT_CHARS:
            batch_span.set_attribute("clean.batch.outcome", "split")
            log.info("batch overran the token budget, halving %d chars", len(part))
            head, tail = split_half(part)
            results = await asyncio.gather(
                clean_one(provider, system_prompt, head, client, sem, depth + 1),
                clean_one(provider, system_prompt, tail, client, sem, depth + 1))
            return "\n\n".join(r[0] for r in results), any(r[1] for r in results)
        batch_span.set_attribute("clean.batch.outcome", "fallback_budget")
        return part, True
    except Exception as exc:
        batch_span.set_attribute("clean.batch.outcome", "fallback_error")
        batch_span.record_exception(exc)
        log.warning("batch fell back to raw text: %s", type(exc).__name__)
        return part, True
    finally:
        batch_span.end()

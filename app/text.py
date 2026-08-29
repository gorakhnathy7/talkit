"""Batching, citation stripping, and the split into narration chunks."""

import re

from app.config import CHUNK_TARGET

def _fit(part: str, size: int) -> list[str]:
    """Cut an over-budget paragraph down at the best boundary available.

    Extraction does not reliably produce blank lines -- a PDF whose text layer
    uses single newlines throughout arrives as one enormous paragraph. Emitting
    that intact sends a batch several times the intended size to a model with a
    fixed token ceiling, which then overruns, halves and retries: slower than
    splitting up front, and it collapses the whole paper into one unit of work
    with no progress to report and nothing to resume from.
    """
    if len(part) <= size:
        return [part]
    head, tail = split_half(part)

    if not head or not tail:
        return [part]
    return _fit(head, size) + _fit(tail, size)

def batch_text(text: str, size: int) -> list[str]:
    """Split on paragraph boundaries into batches of roughly `size` characters.

    Each batch is cleaned by a separate model call with no sight of the others,
    so cutting mid-sentence makes the model invent words to repair both halves.
    Paragraph breaks are preferred for that reason; sentence ends are the
    fallback when a paragraph is too big on its own.
    """
    out, cur = [], ""
    for para in text.split("\n\n"):
        if len(cur) + len(para) > size and cur:
            out.append(cur)
            cur = para
        else:
            cur = f"{cur}\n\n{para}" if cur else para
    if cur.strip():
        out.append(cur)
    return [piece for batch in out for piece in _fit(batch, size)]

CITATION_MARKER = re.compile(r"\s*\[\s*\d+(?:\s*[,;–—-]\s*\d+)*\s*\]")

def strip_citation_markers(text: str) -> str:
    """Delete citation markers regardless of what the model did.

    The prompt asks for this and the model mostly complies, but a survivor is a
    voice saying "bracket thirty three" mid-sentence.
    """
    text = CITATION_MARKER.sub("", text)

    return re.sub(r"\s+([.,;:])", r"\1", text)

def split_half(text: str) -> tuple[str, str]:
    """Cut roughly in half, preferring a paragraph break, then a sentence end."""
    mid = len(text) // 2
    for pattern in (r"\n\n", r"(?<=[.!?])\s"):
        cuts = [m.start() for m in re.finditer(pattern, text)]
        if cuts:
            best = min(cuts, key=lambda c: abs(c - mid))
            if 0 < best < len(text) - 1:
                return text[:best].strip(), text[best:].strip()
    return text[:mid].strip(), text[mid:].strip()

def to_chunks(script: str) -> list[str]:
    """Group sentences into narration chunks of roughly CHUNK_TARGET characters.

    A chunk is one audio file, one tick on the spine, one resume point, and the
    passage sent as CURRENT PASSAGE when a question is asked.
    """
    script = re.sub(r"\n{3,}", "\n\n", script).strip()

    sentences = re.split(r"(?<=[.!?])\s+|\n+", script)
    chunks, cur = [], ""
    for s in sentences:
        s = s.strip()
        if not s:
            continue
        if len(cur) + len(s) + 1 > CHUNK_TARGET and cur:
            chunks.append(cur.strip())
            cur = s
        else:
            cur = f"{cur} {s}" if cur else s
    if cur.strip():
        chunks.append(cur.strip())

    return [c for c in chunks if len(c) > 2]

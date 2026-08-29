"""PDF text extraction and back-matter removal."""

import re

import pymupdf as fitz

INVISIBLE = re.compile(r"[​-‏  ﻿]")

LIST_ITEM = re.compile(r"^\s*(?:[•●▪◦⁃*–—-]|\d+[.)])\s")

JUNK_TITLE = re.compile(r"^(microsoft word|untitled|document\d*|paper|\.?doc|slide)",
                        re.IGNORECASE)

def _tidy(line: str) -> str:
    return INVISIBLE.sub("", line).strip()

def _looks_like_a_title(line: str) -> bool:
    if len(line) <= 12 or len(line) > 300:
        return False
    if line.lower().startswith(("arxiv", "http", "doi:", "issn")):
        return False
    if LIST_ITEM.match(line):
        return False

    return not line.endswith((".", ",", ";", ":"))

def extract_pdf(data: bytes) -> tuple[str, str]:
    """Pull the text layer and a best-guess title out of an uploaded PDF.

    Reads only the text layer, so a scanned PDF yields almost nothing and the
    caller rejects it on length.
    """
    doc = fitz.open(stream=data, filetype="pdf")

    meta = _tidy((doc.metadata or {}).get("title") or "")
    title = meta if len(meta) > 4 and not JUNK_TITLE.match(meta) else ""

    pages = [p.get_text("text") for p in doc]
    if not title and pages:
        for line in pages[0].splitlines():
            line = _tidy(line)
            if _looks_like_a_title(line):
                title = line
                break
    doc.close()
    return (title or "Untitled paper"), "\n".join(pages)

def strip_back_matter(text: str) -> str:
    """Cut the bibliography off before the model sees it.

    The prompt asks for this too, but the model stops recognising a reference
    list once batches are small enough that it is just names and years.
    """

    heading = re.compile(r"^[\s\d.]*(references|bibliography)\s*$",
                         re.IGNORECASE | re.MULTILINE)
    cuts = [m.start() for m in heading.finditer(text)]

    cuts = [c for c in cuts if c > len(text) * 0.5]
    return text[:cuts[-1]].rstrip() if cuts else text

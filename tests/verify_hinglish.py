"""Hinglish path, end to end against a running server.

Run: .venv/bin/python tests/verify_hinglish.py  (server must be running)
"""
import io
import os
import re
import sys
import time
import wave

import httpx

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from live import session, upload_and_wait

PDF_URL = "https://arxiv.org/pdf/1706.03762v7"
QUESTION = "Encoder layer mein kaun se do sub-layers hote hain?"

ok = lambda m: print(f"  \033[32mPASS\033[0m {m}")
bad = lambda m: print(f"  \033[31mFAIL\033[0m {m}")
failures = []

def check(cond, msg):
    (ok if cond else bad)(msg)
    if not cond:
        failures.append(msg)
    return cond

DEVANAGARI = re.compile(r"[ऀ-ॿ]")

HINDI_MARKERS = re.compile(
    r"\b(hai|hain|ka|ki|ke|ko|se|mein|par|aur|ye|yeh|woh|nahi|karta|karte|karti|"
    r"kiya|hota|hoti|hote|liye|jo|bhi|tarah|sakta|sakte|gaya|gayi)\b", re.I)

TERMS = ["attention", "encoder", "decoder", "transformer", "model"]

C = session()

print("\n\033[1m1. POST /api/documents  (lang=hinglish)\033[0m")
pdf = httpx.get(PDF_URL, timeout=120, follow_redirects=True,
                headers={"User-Agent": "verify/1.0"}).content
t0 = time.monotonic()
up = upload_and_wait(C, pdf, clean="true", lang="hinglish")
dt = time.monotonic() - t0
chunks, doc_id = up["chunks"], up["doc_id"]
print(f"     {up['count']} chunks in {dt:.0f}s | lang={up.get('lang')} "
      f"tts={up.get('tts_language')}")
check(up.get("lang") == "hinglish", "server echoed lang=hinglish")
check(up.get("tts_language") == "hi-IN", "tts language switched to hi-IN")

print("\n     \033[1mfirst three chunks:\033[0m")
for n, c in enumerate(chunks[:3]):
    print(f"\n     \033[36m[{n}]\033[0m {c}")

body = " ".join(chunks)
deva = DEVANAGARI.findall(body)
markers = HINDI_MARKERS.findall(body)
per_chunk = sum(1 for c in chunks if HINDI_MARKERS.search(c))
print(f"\n     devanagari chars: {len(deva)}")
print(f"     hindi markers:    {len(markers)}  in {per_chunk}/{len(chunks)} chunks")
missing = [t for t in TERMS if t.lower() not in body.lower()]
print(f"     english terms kept: {[t for t in TERMS if t not in missing]}")
check(len(deva) == 0, f"latin script only, no devanagari ({len(deva)} chars)")
check(per_chunk / len(chunks) >= 0.8,
      f"hinglish throughout, not just the start ({per_chunk}/{len(chunks)} chunks)")
check(not missing, f"technical terms left in english (missing: {missing})")
check(not re.search(r"\[\d+", body), "citation markers still stripped")

greek = re.findall(r"[α-ωΑ-Ωϵ]", body)
print(f"     stray greek/symbol chars: {len(greek)}  {sorted(set(greek))[:8]}")
check(len(greek) <= 3, f"inline symbols spoken out, not left raw ({len(greek)} left)")

print("\n\033[1m2. POST /api/tts  (hi-IN) then /api/stt round-trip\033[0m")
sample = next(c for c in chunks if HINDI_MARKERS.search(c))[:220]
print(f"     sent:  {sample}")
r = C.post("/api/tts", json={"text": sample, "language_code": "hi-IN"},
               timeout=120)
check(r.status_code == 200, f"tts status 200 (got {r.status_code})")
if r.status_code == 200:
    audio = r.content
    check(audio[:4] == b"RIFF", "RIFF magic present")
    with wave.open(io.BytesIO(audio)) as w:
        dur = w.getnframes() / float(w.getframerate())
    print(f"     {len(audio)} bytes | {dur:.2f}s")
    check(dur > 1.0, f"nonzero duration ({dur:.2f}s)")

    s = C.post("/api/stt",
                   files={"audio": ("u.wav", io.BytesIO(audio), "audio/wav")},
                   timeout=120)
    heard = (s.json().get("transcript") or "").strip()
    print(f"     heard: {heard[:220]}")
    check(bool(heard), "hinglish narration transcribes back to something")

print("\n\033[1m3. POST /api/ask  (question in Hinglish)\033[0m")
r = C.post("/api/ask",
               json={"doc_id": doc_id, "question": QUESTION, "chunk_index": 3,
                     "history": []}, timeout=180)
check(r.status_code == 200, f"status 200 (got {r.status_code})")
if r.status_code == 200:
    answer = r.json()["answer"]
    print(f"     Q: {QUESTION}")
    print(f"     A: {answer}")
    check(bool(answer.strip()), "answer is non-empty")
    check(not DEVANAGARI.search(answer), "answer is latin script")
    check(bool(HINDI_MARKERS.search(answer)), "answer is actually hinglish, not english")
    check(not re.findall(r"</?think>", answer), "no leaked reasoning tags")
    check(not re.findall(r"[*_#`]", answer), "no markdown")

print("\n" + "=" * 72)
if failures:
    print(f"\033[31m{len(failures)} CHECK(S) FAILED\033[0m")
    for f_ in failures:
        print(f"  - {f_}")
    sys.exit(1)
print("\033[32mHinglish path verified end to end.\033[0m")
print("=" * 72)

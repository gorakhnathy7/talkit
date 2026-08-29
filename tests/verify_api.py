"""End-to-end verification against a running server.

Exercises all four Sarvam calls for real:
  TTS -> WAV validity -> STT round-trip -> PDF upload -> ask

Needs a signed-in account, because every endpoint below is gated on one:

    export VERIFY_EMAIL=you@example.com VERIFY_PASSWORD=...
    .venv/bin/python tests/verify_api.py

Costs credits, which is why CI does not run it.
"""
import io
import os
import re
import struct
import sys
import wave

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import httpx

from live import BASE, session, upload_and_wait
SPOKEN = "The encoder maps an input sequence to a sequence of continuous representations."
PDF_URL = "https://arxiv.org/pdf/1706.03762v7"
QUESTION = "What are the two sub-layers in each encoder layer?"

ok = lambda m: print(f"  \033[32mPASS\033[0m {m}")
bad = lambda m: print(f"  \033[31mFAIL\033[0m {m}")
failures = []

def check(cond, msg):
    (ok if cond else bad)(msg)
    if not cond:
        failures.append(msg)
    return cond

def head(title):
    print(f"\n\033[1m{title}\033[0m")

head("0. health and sign-in")
h = httpx.get(f"{BASE}/api/health", timeout=10).json()
print(f"     {h}")
C = session()
check(h.get("key_loaded") is True, "key_loaded is true")

head("1. POST /api/tts")
r = C.post("/api/tts", json={"text": SPOKEN}, timeout=120)
check(r.status_code == 200, f"status 200 (got {r.status_code})")
if r.status_code != 200:
    print(f"     {r.text[:300]}")
    sys.exit(1)

audio = r.content
check(r.headers.get("content-type", "").startswith("audio/"),
      f"content-type is audio/* (got {r.headers.get('content-type')})")
check(audio[:4] == b"RIFF", f"RIFF magic present (got {audio[:4]!r})")
check(audio[8:12] == b"WAVE", f"WAVE form type (got {audio[8:12]!r})")

riff_size = struct.unpack("<I", audio[4:8])[0]
check(abs(riff_size - (len(audio) - 8)) <= 2,
      f"RIFF size field {riff_size} matches payload {len(audio) - 8}")

with wave.open(io.BytesIO(audio)) as w:
    frames, rate, ch, width = w.getnframes(), w.getframerate(), w.getnchannels(), w.getsampwidth()
    dur = frames / float(rate)
print(f"     {len(audio)} bytes | {rate} Hz | {ch}ch | {width * 8}-bit | {dur:.2f}s")
check(dur > 0.5, f"nonzero duration ({dur:.2f}s)")
check(frames > 0, "nonzero frame count")

head("2. POST /api/stt  (round-trip of the WAV just generated)")
r = C.post("/api/stt",
               files={"audio": ("utterance.wav", io.BytesIO(audio), "audio/wav")},
               timeout=120)
check(r.status_code == 200, f"status 200 (got {r.status_code})")
if r.status_code != 200:
    print(f"     {r.text[:300]}")
    sys.exit(1)

body = r.json()
transcript = (body.get("transcript") or "").strip()
print(f"     sent:  {SPOKEN!r}")
print(f"     heard: {transcript!r}")
print(f"     lang:  {body.get('language_code')}")
check(bool(transcript), "transcript is non-empty")

norm = lambda s: set(re.findall(r"[a-z]+", s.lower()))
sent_w, heard_w = norm(SPOKEN), norm(transcript)
overlap = len(sent_w & heard_w) / max(1, len(sent_w))
print(f"     word overlap: {overlap:.0%}  (missing: {sorted(sent_w - heard_w) or 'none'})")
check(overlap >= 0.6, f"transcript roughly matches ({overlap:.0%} of words recovered)")

head("3. POST /api/documents  (real arXiv paper)")
print(f"     downloading {PDF_URL}")
pdf = httpx.get(PDF_URL, timeout=120, follow_redirects=True,
                headers={"User-Agent": "audiobook-verify/1.0"}).content
check(pdf[:4] == b"%PDF", f"downloaded a PDF ({len(pdf)} bytes)")

up = upload_and_wait(C, pdf, clean="true")
doc_id, chunks = up["doc_id"], up["chunks"]
print(f"     title:  {up['title']!r}")
print(f"     doc_id: {doc_id}   chunks: {up['count']}")
check(isinstance(chunks, list) and len(chunks) > 5, f"chunks array is populated ({len(chunks)})")
check(len(up["title"]) > 5, "title looks sensible")

print("\n     \033[1mfirst three chunks — eyeball the cleaning:\033[0m")
for n, c in enumerate(chunks[:3]):
    print(f"\n     \033[36m[{n}]\033[0m {c}")

joined = " ".join(chunks)
cites = re.findall(r"\[\d+(?:,\s*\d+)*\]", joined)
etal = re.findall(r"et al\.", joined)
arxiv = re.findall(r"arXiv:\d{4}\.\d{4,5}", joined)
print(f"\n     residual [12]-style citation markers: {len(cites)}  {cites[:5]}")
print(f"     residual 'et al.':                    {len(etal)}")
print(f"     residual arXiv ids:                   {len(arxiv)}")
check(len(cites) <= 3, f"citation markers stripped ({len(cites)} left)")
check(len(arxiv) == 0, f"arXiv identifiers stripped ({len(arxiv)} left)")

head("4. POST /api/ask")
r = C.post("/api/ask",
               json={"doc_id": doc_id, "question": QUESTION, "chunk_index": 3, "history": []},
               timeout=180)
check(r.status_code == 200, f"status 200 (got {r.status_code})")
if r.status_code != 200:
    print(f"     {r.text[:300]}")
    sys.exit(1)

answer = r.json()["answer"]
print(f"     Q: {QUESTION}")
print(f"     A: {answer}")
check(bool(answer.strip()), "answer is non-empty")

md_char = re.findall(r"[*_#`]", answer)
bullets = re.findall(r"(?m)^\s*[-•*]\s+", answer)
numbered = re.findall(r"(?m)^\s*\d+[.)]\s+", answer)
latex = re.findall(r"\$|\\[a-zA-Z]+\{", answer)
think = re.findall(r"</?think>", answer)
echo = answer.strip().lower().startswith(QUESTION.lower()[:30])
check(not think, f"no leaked reasoning tags ({think})")
check(not echo, "answer does not open by repeating the question back")
check(not md_char, f"no markdown emphasis chars ({md_char})")
check(not bullets, f"no bullet lines ({bullets})")
check(not numbered, f"no numbered-list lines ({numbered})")
check(not latex, f"no LaTeX ({latex})")
sentences = [s for s in re.split(r"(?<=[.!?])\s+", answer.strip()) if s]
print(f"     {len(sentences)} sentences, {len(answer)} chars")

print("\n" + "=" * 72)
if failures:
    print(f"\033[31m{len(failures)} CHECK(S) FAILED\033[0m")
    for f_ in failures:
        print(f"  - {f_}")
    sys.exit(1)
print("\033[32mAll checks passed — all four Sarvam calls exercised for real.\033[0m")
print("=" * 72)

# Talkit

Upload a research paper. It reads it aloud. Interrupt it out loud, ask a
question, get an answer, and it picks up where it stopped.

English, Hindi, Kannada, or Hinglish. Bring your own API keys.

**[talkit-yyqi.onrender.com](https://talkit-yyqi.onrender.com)** — free hosting,
so it sleeps after fifteen minutes idle and takes about a minute to wake.

## How it works

| Step | What runs |
|---|---|
| PDF to text | PyMuPDF text layer, then a model rewrites it as a read-aloud script |
| Narration | `bulbul:v3` via `/text-to-speech` |
| Hearing you | `saaras:v3` via `/speech-to-text` |
| Answering | The whole paper plus your current passage, in context |

Speech is always Sarvam — Anthropic ships no TTS or STT. The text work,
rewriting the paper and answering questions, is your choice of `sarvam-105b`
or Claude.

The microphone runs continuously through an `AudioContext` at 16 kHz. A
frame-by-frame RMS tracker keeps an adaptive noise floor, so the trigger
threshold follows the room rather than a hardcoded number. Speech opens a
capture that includes two seconds of pre-roll, which is why the first word of a
question is never clipped. Narration ducks to a murmur within half a second of
detecting speech, before anything has been transcribed; if the transcript turns
out not to be a command, the volume comes back. Nothing is streamed to Sarvam
during the forty minutes you spend listening.

## Architecture

```
browser ──── FastAPI ──── Postgres
   │            │            ▲
   │            │            │ claim: SELECT ... FOR UPDATE SKIP LOCKED
   │            └── worker ──┘
   │                 │
   │                 └── Sarvam / Anthropic
   └── Web Audio API: capture, VAD, WAV encoding
```

`POST /api/documents` returns `202` in under a second: it extracts the text,
splits it into batch rows, and queues the document. A worker claims it, cleans each batch, and
commits the result as it lands — so the progress bar counts rows rather than
animating, and a restart resumes rather than paying twice.

The queue is Postgres, not Redis. Throughput is a few papers, job state and
document rows commit in one transaction, and `SKIP LOCKED` gives the claim
semantics a broker would. See [DECISIONS.md](DECISIONS.md).

## Stack

**Backend** — Python 3.13, FastAPI, uvicorn, Pydantic v2, SQLAlchemy 2.0
(async), psycopg 3, Alembic, PostgreSQL 16, httpx, PyMuPDF

**Auth** — argon2id via argon2-cffi, server-side sessions as database rows,
Google OAuth 2.0, Fernet for API keys at rest, Brevo for transactional mail

**Observability** — OpenTelemetry SDK, traces and logs over OTLP/HTTP,
FastAPI and httpx auto-instrumentation. Any OTLP backend; two environment
variables

**Models** — Sarvam `bulbul:v3`, `saaras:v3`, `sarvam-105b`; Anthropic SDK for
Claude

**Frontend** — no framework, no bundler, no build step. Web Audio API,
in-browser WAV encoding

**Tests** — pytest, pytest-asyncio, and a Node script that parses the shipped
HTML so the command matcher cannot drift from what it tests

## Run it

```bash
docker-compose up -d                  # Postgres
pip install -r requirements-dev.txt   # requirements.txt alone for the app
cp .env.example .env                  # then set APP_SECRET_KEY
alembic upgrade head
python app.py
```

Open `http://localhost:8000`, create an account, add a Sarvam key from
[dashboard.sarvam.ai](https://dashboard.sarvam.ai), upload a paper.

Without `BREVO_API_KEY`, verification and reset links are logged instead of
emailed. That is the intended development path.

**Wear earphones.** On speakers the microphone hears the narration.

To deploy it, `Dockerfile` and `render.yaml` describe the whole service and its
database. The settings that must differ from local development, and why each one
matters, are in [docs/DEPLOY.md](docs/DEPLOY.md).

## Tests

```bash
python -m pyflakes app tests      # catches what tests cannot: unimported names
pytest                            # backend, offline
node tests/test_commands.mjs      # command matcher, offline
```

Both run in CI. The live suites cost API credits and do not:

```bash
export VERIFY_EMAIL=you@example.com VERIFY_PASSWORD=...
python tests/verify_api.py        # server must be running
python tests/verify_hinglish.py
```

## Talking to it

| You say | What happens |
|---|---|
| pause / wait / stop / question / ruko | Narration stops, cursor saved |
| pause, what is multi-head attention | Stops *and* asks, in one breath |
| anything else while paused | Treated as a question about the paper |
| continue / resume / aage / chaliye | Resumes, rewound 1.5s for context |
| next | Skips to the following passage |
| repeat | Replays the current passage |

A command has to lead the sentence, or be the whole of a short one. "How does
this continue past layer six" is a question, not a resume. `space` toggles
pause, `Q` starts a question, and clicking any tick on the spine jumps there.

## Known edges

- Scanned PDFs have no text layer and are rejected.
- Input is capped at 60k characters. On Sarvam a long paper takes 90 seconds to
  three minutes before the first word plays; measured across five runs of the
  Attention paper: 92s, 137s, 178s. The spread is the API's.
- `sarvam-105b` is a reasoning model and the starter tier caps `max_tokens` at
  4096, which the reasoning pass alone can exhaust. That is why cleaning batches
  are 1600 characters, and 1100 when translating. Claude has no such ceiling, so
  its batches are 8000.
- Two-column layouts with floating figures sometimes interleave at extraction.
- `ScriptProcessorNode` is deprecated; an `AudioWorklet` is the real answer.
- Rate limiting is per-process and in-memory. Behind a proxy, set
  `TRUSTED_PROXIES` or every client shares the proxy's bucket.
- Only English, Hindi, Kannada and Hinglish are offered. `bulbul:v3` accepts
  eleven codes and the prompt template handles any of them, but the rest were
  offered once and taken back out: they had never been listened to.

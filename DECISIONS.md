# Design decisions

Why each choice was made, and what the best alternative would have cost.

---

## Both password and OAuth login, sharing one account

Passwords alone mean a reset flow and breach liability. OAuth alone hides the
engineering and forces every user through a third party. Supporting both is
more interesting than either, because the hard problem is neither one — it is
what happens when the same person uses both.

**The attack that shapes the design.** Someone signs up with a password as
`alice@example.com`, never proving they own it. Alice later signs in with
Google, which reports the same address. Naive email matching links her identity
to the attacker's account, handing over her papers and her API keys.

**The rule:** auto-link only when both sides have a verified email. Google
reports verification status; trust it. That makes email verification on the
password side load-bearing rather than optional. If either side is unverified,
refuse to link — make the user sign in with the original method and link from
settings.

Two rules follow from a nullable `password_hash`: a reset on an OAuth-only
account must not quietly mint a password that bypasses the provider, and
unlinking must refuse if it would leave the account with no way back in.

## Google, not GitHub

Google fits the audience: the people reading research papers are academics and
students, and they all have Google accounts. GitHub would have been quicker to
wire up — one page in developer settings versus a Cloud project, a consent
screen, and per-environment redirect URIs — but both are free, and the
difference is roughly fifteen minutes of one-time setup against a permanently
narrower audience.

Google's ID token carries an `email_verified` claim, which is exactly what the
linking rule above needs.

The `identities` table is keyed on `(provider, provider_user_id)`, so adding a
second provider later is additive rather than a migration.

## argon2id, not bcrypt

argon2id is the current OWASP recommendation and is memory-hard, which makes GPU
cracking far more expensive. bcrypt is battle-tested and needs no tuning, but it
silently truncates input past 72 bytes.

The one real argument for bcrypt is that argon2id's memory parameter can OOM a
very small deploy box. If the deploy target turns out to be tight, revisit.

## Server-side sessions, not JWT

A session is revocable by deleting a row, and an httponly cookie is invisible to
XSS. A JWT is stateless and scales across servers without a shared store — but
revoking one needs a blocklist lookup, which is the database round-trip JWTs
existed to avoid, and it usually ends up in `localStorage` where any XSS lifts
it. JWT wins at a scale this does not have.

## Postgres everywhere, no SQLite

SQLite would only ever have been the development database, since production was
always going to be Postgres. That buys zero-setup local development and pays for
it with a permanent parity gap against the thing actually shipped.

Specifically: Alembic needs batch mode for SQLite, so every migration that alters
a column gets written through a compatibility shim Postgres never uses. SQLite
has type affinity rather than enforcement and ignores column lengths, so a
400-character string in a `String(255)` email column passes locally and fails in
production. And SQLite is single-writer, so concurrent-upload contention cannot
be reproduced at all.

**What it costs:** running the project now needs Docker, or Postgres installed
natively. A real barrier for anyone cloning the repo, and a small one for anyone
likely to.

## Keys encrypted at rest with Fernet

API keys are the user's money. A leaked backup or a dumped table should not hand
out working credentials.

**Be honest about the limit.** This protects data at rest. It does not protect
against a compromised host, because the application must decrypt to use the key,
so the material is on the same machine. Envelope encryption with a KMS is the
real answer and is out of scope.

The stronger alternative — never store keys, keep them in `sessionStorage` and
send them per request — is incompatible with accounts. You could not resume a
paper tomorrow without re-pasting, and a long cleanup job could not outlive the
tab.

## Papers are per-user, never shared

Two users uploading the same arXiv paper get two independent copies, each cleaned
with their own key at their own cost. Sharing would halve that cost and leak
nothing, since the papers are public — but it couples accounts together for an
optimization, and every query gets an ownership check either way.

## Speech is always Sarvam

Anthropic ships no TTS or STT, so this is not really a choice. The alternatives
were considered and rejected: the browser Web Speech API is effectively
Chrome-only for recognition, pipes audio to Google, and adopting it would delete
the adaptive-noise-floor and pre-roll pipeline that makes barge-in work.
Self-hosting Whisper and Piper removes per-use cost but needs a GPU box and turns
deployment into shipping model weights.

## Claude as an option for the text work

Ollama was considered first and is the right answer for a tool running on your
own machine — but wrong here. A hosted backend cannot reach a model server on the
user's laptop without tunneling. Once the app is hosted, the text provider has to
be hosted too.

Beyond the architecture, the choice buys something concrete. `CLEAN_BATCH_CHARS`
is pinned at 1600 solely to dodge Sarvam's 4096-token starter-tier ceiling, which
the reasoning pass alone can exhaust. That ceiling does not exist on Claude, so
the Claude path can use far larger batches — fewer round trips, less
halve-and-retry, faster time to first word.

**Cost:** two code paths, two failure modes, and possibly two versions of the
read-aloud prompt, since models respond differently to the same instructions.

## `claude-opus-5` by default, with a dropdown

Rewriting academic prose as a read-aloud script is a rewriting task, not a
reasoning one, so a cheaper model would plausibly do it well. But it is the
user's key and the user's money — the right move is to expose the choice rather
than quietly downgrade on their behalf.

One implementation note: on Opus 5 thinking is on by default and `max_tokens`
caps thinking plus output together. The cleanup batches need generous headroom
or scripts truncate mid-sentence.

## Language chosen per paper, at upload

Hinglish already works and has its own verification suite. Making it a per-paper
choice at upload rather than an account setting matches how it is actually used —
the same person may want one paper in English and another in Hinglish. Both
providers implement the pass.

## Restructure before auth and database

Every later phase edits the same file, so doing the move last means rewriting all
the auth, database, and provider code during the refactor. It is also the only
phase where the existing tests fully prove correctness, since behaviour does not
change.

**Cost:** four steps of pure motion with nothing new to look at — the part most
likely to feel like stalling.

## Tag the prototype first

The current version works and is verified against the live API. Tagging costs ten
minutes and means that if the rebuild stalls halfway, `main` still holds a
finished small project rather than an unfinished large one. That is the most
likely failure mode here and the only insurance against it.


## The queue lives in Postgres, not Redis

Cleaning a paper is ninety seconds to three minutes of paid API calls. It ran
inside the upload request, which is wrong for five separate reasons and only
one of them is the timeout: there was nowhere to report progress, a restart
lost work already paid for, a reload had no way to be idempotent, and every
upload pinned a connection for minutes. Raising a proxy timeout fixes one of
the five.

So: accept fast, work elsewhere, report separately. Upload returns `202` with a
document id, a worker claims the job, the browser polls.

**Rejected: Redis with Celery or arq.** The correct answer at scale, and the
wrong one here. Throughput is a few papers a day. A broker is another service
to run, deploy and monitor, and it splits job state from document rows so the
two can disagree. `SELECT ... FOR UPDATE SKIP LOCKED` gives the same claim
semantics inside the database that already holds the data, in the same
transaction. The right time to add a broker is when there is a limit to name.

**Rejected: an in-process background task.** One line to write, and it fixes
only the timeout. It dies with the process, cannot be retried, and does not
survive a deploy.

Each batch commits as it finishes rather than at the end. That is what makes
the progress count real — it is rows in a table, not an animation — and what
lets a restart resume from batch twelve instead of paying for it again.

Leases handle the other half: a worker that dies mid-clean leaves the document
claimed, and without an expiry it would sit there forever.

## Telemetry is OpenTelemetry, and the vendor is two variables

Spans are created unconditionally. With no exporter configured the global
provider stays a no-op, so instrumentation costs nothing on a fresh clone and
nothing has to be guarded behind a feature check.

No vendor SDK is imported and no vendor name appears in the code. Honeycomb is
`OTEL_EXPORTER_OTLP_ENDPOINT` and a header; Grafana, SigNoz or a local Jaeger
are the same two variables.

**Rejected: SigNoz Cloud and OpenObserve Cloud**, which were the first two
candidates. Neither has a free tier any more — OpenObserve discontinued theirs
outright. Honeycomb's is 20M events a month, which for a trace of sixty spans
per upload is not a constraint.

Logs go through the same exporter, and the reason is correlation rather than
storage: each record carries the trace and span id of the work that emitted it,
so "this upload took four minutes" and "this batch fell back to raw text" are
one investigation instead of two systems.

## Only languages that have been listened to are offered

`bulbul:v3` accepts eleven language codes and the prompt template handles any of
them. Ten Indian languages were offered on that basis and taken back out a few
hours later, because accepting a language whose narration nobody has ever heard
is a claim rather than a feature — and tried for real, most of them did not
work.

English, Hindi, Kannada and Hinglish remain. Hinglish is not a language code: it
is romanised Hindi read with `hi-IN` prosody, so it shares Hindi's voice and
needs its own prompt. Collapsing the two would narrate Latin text as though it
were Devanagari.

Technical vocabulary stays in English in every language. That is how a
researcher actually explains a paper in Kannada; translating "attention" makes
it harder to follow, not easier.

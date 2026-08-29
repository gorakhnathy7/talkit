# Talkit — status

What is built, what is known to be missing, and what has never been run. The
reasoning behind each decision is in [DECISIONS.md](DECISIONS.md).

## Architecture

| Concern | Decision |
|---|---|
| Auth | Email + password (argon2id) and Google OAuth, sharing one account |
| Sessions | Server-side, httponly cookie. Revocable by deleting a row |
| Storage | Postgres everywhere — local, CI, production. SQLAlchemy + Alembic |
| Keys | Per user, Fernet-encrypted at rest, never returned by any endpoint |
| Cleaning | Queued on upload, run by a worker, one batch committed at a time |
| Queue | Postgres, `SELECT ... FOR UPDATE SKIP LOCKED`, with leases |
| Speech | Always Sarvam — `bulbul:v3` narrates, `saaras:v3` listens |
| Text | User's choice of `sarvam-105b` or Claude, with a model dropdown |
| Language | Chosen per paper at upload: English, Hindi, Kannada or Hinglish |
| Isolation | Every paper belongs to one user. `404`, not `403`, for anyone else's |
| Telemetry | OpenTelemetry traces and logs over OTLP. Vendor is two variables |

## Built

Accounts, verification and password reset over Brevo · Google OAuth ·
per-user encrypted API keys, validated against the live API before storage ·
upload, queue and worker with progress, leases and resumption · reader with
voice interrupt, question answering and resume-to-the-second · library with
progress and deletion · settings for keys and model choice · tracing and logs.

## Not done

**Never run.** Password reset end to end · mobile · Hindi and Kannada beyond a
first attempt.

Run once, against the deployment: sign-up and email verification through Brevo ·
Google sign-in · upload and cleaning with Claude as the text model. Once is not
a guarantee, but it is no longer never.

**Features.** The question thread is in memory only and is lost on refresh —
listening position survives and the questions do not, which is the
inconsistency users will notice first. A batch that falls back to raw text is
recorded and never surfaced, so a listener hears citation markers with no
explanation. No re-processing a paper in another language without re-uploading,
no email change, no library search.

**Interface.** The reader is desktop-first and its responsive rules are four
lines. `/` serves the library and redirects, so a signed-out visitor sees a
flash of the wrong page. No dark mode, no loading skeletons, no explanation
before the microphone permission prompt.

**Deployment.** Live at [talkit-yyqi.onrender.com](https://talkit-yyqi.onrender.com)
on Render's free tier, with Postgres on Neon. Details and the settings that have
to change are in [docs/DEPLOY.md](docs/DEPLOY.md).

Free hosting shows: the service sleeps after fifteen minutes without a request
and takes about a minute to wake, so the first visitor after a quiet spell
waits. The Google consent screen is still in testing, which means only
allowlisted accounts can sign in with it.

**Known defects.** `split_half` accepts a boundary far from the midpoint when
sentence ends are sparse, so a batch that has to be halved can be halved
unevenly.

## Verification

```bash
pytest                            # 85 tests, offline
node tests/test_commands.mjs      # 30 assertions, offline, parses the shipped HTML
```

Both run in CI against a Postgres service container, behind a pyflakes pass
that exists because three auth endpoints once returned 500 in production over
names that were used and never imported, while the suite stayed green. The live suites exercise
every Sarvam call for real and cost credits, so CI does not run them; they need
`VERIFY_EMAIL` and `VERIFY_PASSWORD` for an account on the target server.

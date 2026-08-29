# Deploying

The application is a container and a Postgres database. Nothing is written to
disk — PDFs are read into memory, text goes to Postgres, audio is generated per
request — so any host that runs a container will do.

`render.yaml` declares the whole deployment: the service, the database, and every
setting that differs from local development. It exists so a rebuild from scratch
is one reviewed diff rather than someone's memory of which dashboard fields were
filled in.

## The settings that have to change

Local defaults are wrong in production on purpose — the safe value is the default
where one exists, and the rest fail loudly rather than quietly.

| Variable | Local | Production | What goes wrong otherwise |
|---|---|---|---|
| `APP_SECRET_KEY` | any value | generated once, then never changed | It derives the key that encrypts stored API keys. A new value on each deploy silently makes every stored key undecryptable |
| `PUBLIC_BASE_URL` | unset | `https://your-host` (on Render, taken from `RENDER_EXTERNAL_URL`) | Emailed links fall back to the request's `Host`, so an attacker can request someone's reset and point the genuine mail at a host they control |
| `ALLOWED_HOSTS` | `localhost,127.0.0.1` | your hostname (on Render, taken from `RENDER_EXTERNAL_HOSTNAME`) | Any `Host` is accepted, which is the same hole from the other side |
| `COOKIE_SECURE` | `false` | `true` (the default) | Session cookies travel over plain http |
| `TRUSTED_PROXIES` | `0` | `1` behind a platform router | Every visitor arrives from the proxy's address, so they all share one rate-limit bucket. Setting it without a proxy is the opposite bug: any client can forge its own |
| `GOOGLE_REDIRECT_URI` | derived | derived from `PUBLIC_BASE_URL` | Google compares it byte for byte with the registered value. Only set it explicitly if the callback is not on this origin — but it must still be registered in the console either way |
| `DATABASE_URL` | from compose | from the managed database | — |

`WORKER_IN_PROCESS=true` runs the cleaning worker inside the web process, which
is right for a single instance. The queue lives in Postgres, so scaling out is
running `python -m app.worker` as a second service with the flag off — no code
change.

## Render

Blueprints are deployed from the dashboard; there is no CLI command that creates
one. The CLI can check the file first, which is worth doing before pushing:

```
brew install render          # optional, and only for the check below
render blueprints validate render.yaml
```

Create the database first, at [neon.com](https://neon.com) — a project, then the
connection string. The blueprint does not declare a Render Postgres, because the
free one is **deleted 30 days after it is created**; Neon's free tier is
permanent and wants no card. Copy the **direct** endpoint, not the `-pooler`
one: psycopg prepares statements after a few executions, and pgbouncer in
transaction mode cannot hold them across connections.

Then, in the dashboard: **New → Blueprint**, connect the repository, pick the
branch, review what Render says it will create, and deploy. It reads
`render.yaml` from the repository root.

It will prompt for the values marked `sync: false`: `DATABASE_URL`, the Brevo
pair, the Google client id and secret, and the two OTEL variables. Everything
else is either literal in the file or generated once (`APP_SECRET_KEY`).

## Google

The callback is this application's own route, so it is derived rather than
configured: `PUBLIC_BASE_URL` + `/api/auth/google/callback`. Once the service
exists, that is

```
https://<your-service>.onrender.com/api/auth/google/callback
```

Two things have to happen in the Google console, and neither can be done from
here. Register exactly that URL under the OAuth client's **Authorized redirect
URIs** — Google compares it byte for byte and refuses the exchange on a trailing
slash. And **publish the consent screen**; while it is in Testing only the
accounts on its allowlist can sign in, which looks like a broken button to
everyone else.

`ALLOWED_HOSTS` and `PUBLIC_BASE_URL` are not in the blueprint on purpose.
Render exports `RENDER_EXTERNAL_HOSTNAME` and `RENDER_EXTERNAL_URL` into every
web service, and `config.py` falls back to them, because a hostname is assigned
when the service is created and cannot be committed ahead of it. Set both
explicitly when you add a custom domain; an explicit value always wins.

`healthCheckPath` is `/api/health`. It is the only route exempt from the `Host`
check, because a probe arrives at an internal address carrying whatever `Host`
the router used — a strict check answers 400, the platform reads that as a dead
instance, and restarts a working application in a loop.

## What free actually costs

Both free tiers idle down, and the two idle differently:

- **Render** stops the web service after 15 minutes of no traffic and takes about
  a minute to start it again. The first visitor after a quiet period waits.
- **Neon** suspends compute after 5 minutes and wakes in about a second. The
  engine already sets `pool_pre_ping`, so a connection that died while the
  database was asleep is discarded rather than handed to a request.

The worker no longer keeps the database awake. It waits to be told: an upload
accepted by this process sets a flag the worker is already waiting on, so a
queued document starts immediately, and an idle worker doubles its wait up to
fifteen minutes instead of querying every two seconds. That is what lets a
managed database suspend compute -- a fixed short poll reads as continuous load
and bills as continuous compute for a service nobody is using.

The sharper edge is the worker's lifetime. It runs inside the web process, so a spin-down
mid-cleaning kills it. Leases mean the document is reclaimed on the next start
rather than lost, but a progress bar someone is watching stops until then, and
what restarts the service is a request — so nothing resumes until somebody
reloads the page.

`plan: starter` in `render.yaml` is the first plan that does not spin down. That
is the line between a demo and something a stranger can use.

Free tiers and their limits change; check what is current before launching.

## Anywhere else

The container is the contract, so the work is the same shape elsewhere:

- **Fly** — `fly launch` reads the Dockerfile; put the table above in
  `fly.toml` `[env]` and secrets in `fly secrets set`. Set
  `[[http_service.checks]] path = "/api/health"`.
- **Railway** — detects the Dockerfile; the table goes in service variables.
- **ECS, Cloud Run, Kubernetes** — the image needs `PORT`, the environment above,
  and a reachable Postgres. Move `alembic upgrade head` out of the entrypoint and
  into a release task, because it takes no lock and replicas booting together can
  race on the same revision.

## Before calling it live

The paths below have never been exercised end to end, which makes a deployment
the first real test of them rather than a confirmation:

- Sign up, receive the verification mail, follow the link
- Forgot password, receive the mail, set a new one, confirm old sessions are gone
- Sign in with Google — and note the consent screen must be published, or only
  allowlisted test accounts can get through
- Upload a paper and watch the progress bar to completion on a cold instance

A host that idles the process out will kill the worker mid-job. Leases mean the
document is reclaimed on the next wake rather than lost, but someone watching the
progress bar sees it stall until then.

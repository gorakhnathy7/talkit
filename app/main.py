"""The FastAPI application: middleware, routers, and the pages."""

import asyncio
import hashlib
from contextlib import asynccontextmanager
import logging
import os
import pathlib
import re
import string
import time
from collections import defaultdict, deque

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app import telemetry
from app.api import library, reader, settings as settings_api
from app.auth import google, routes as auth_routes
from app.config import (
    ALLOWED_HOSTS,
    APP_SECRET_KEY,
    COOKIE_SECURE,
    TRUSTED_PROXIES,
    WORKER_IN_PROCESS,
    LANGUAGES,
    GOOGLE_CLIENT_ID,
    RATE_LIMIT_AUTH,
    RATE_LIMIT_UPLOAD,
    MAIL_CONFIGURED,
)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC_DIR = os.path.join(BASE_DIR, "static")
TEMPLATE_DIR = os.path.join(BASE_DIR, "templates")

log = logging.getLogger("talkit.main")

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Run the cleaning worker in-process.

    Convenient for development and for a single machine. The queue lives in
    Postgres, so scaling out is running `python -m app.worker` elsewhere and
    setting WORKER_IN_PROCESS=false -- no code change.
    """
    task = None
    if WORKER_IN_PROCESS:
        from app.worker import run_forever

        task = asyncio.create_task(run_forever())
    yield
    if task:
        task.cancel()


app = FastAPI(title="Talkit", docs_url=None, redoc_url=None,
              lifespan=lifespan)

telemetry.setup(app)

class HostCheck(TrustedHostMiddleware):
    """Reject unknown Host headers, except on the health check.

    A forged Host reaches request.base_url, which is what emailed links fall
    back to, so unknown hosts are closed at the door. But a platform health
    probe is an unrouted request to an internal address, and its Host is
    whatever the load balancer happened to use -- so a strict check answers 400,
    the platform reads that as a dead instance, and restarts a working
    application forever.

    /api/health is exempt because it can afford to be: it returns fixed booleans,
    builds no URLs from the request, and a test asserts it leaks no values.
    """

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/api/health":
            return await self.app(scope, receive, send)
        return await super().__call__(scope, receive, send)

app.add_middleware(HostCheck, allowed_hosts=ALLOWED_HOSTS + ["testserver"])



_hits: dict[tuple[str, str], deque] = defaultdict(deque)

_LIMITS = {
    "/api/auth/login": RATE_LIMIT_AUTH,
    "/api/auth/signup": RATE_LIMIT_AUTH,
    "/api/auth/reset/request": RATE_LIMIT_AUTH,
    "/api/upload": RATE_LIMIT_UPLOAD,
    # Validating a key makes a real call to a third-party API. Unlimited, this
    # is a credential-stuffing oracle hosted on your IP reputation.
    "/api/settings/keys": RATE_LIMIT_AUTH,
    "/api/auth/verify/resend": RATE_LIMIT_AUTH,
    "/api/auth/reset": RATE_LIMIT_AUTH,
}

def _client_address(request: Request) -> str:
    """Who to hold responsible for this request.

    Behind a proxy the peer address is the proxy, so every user would share one
    bucket and any one of them could lock out the rest. Without a proxy the
    forwarded header is client-controlled and buckets can be forged. Only the
    operator knows which case this is, so TRUSTED_PROXIES says.
    """
    if TRUSTED_PROXIES:
        forwarded = request.headers.get("x-forwarded-for", "")
        hops = [h.strip() for h in forwarded.split(",") if h.strip()]
        if len(hops) >= TRUSTED_PROXIES:
            return hops[-TRUSTED_PROXIES]
    return request.client.host if request.client else "unknown"


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """Defaults every page should have had from the start.

    frame-ancestors matters most here: /settings holds "remove key" and
    "unlink Google", and a framable page with those is a clickjacking target.
    """
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; "
        "img-src 'self' data:; "
        "media-src 'self' blob:; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src https://fonts.gstatic.com; "
        "script-src 'self' 'unsafe-inline'; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'none'; "
        "form-action 'self'")
    if COOKIE_SECURE:
        response.headers.setdefault("Strict-Transport-Security",
                                    "max-age=31536000; includeSubDomains")
    return response


@app.middleware("http")
async def rate_limit(request: Request, call_next):
    limit = _LIMITS.get(request.url.path)
    if limit and request.method == "POST":
        allowed, window = limit

        who = _client_address(request)
        bucket = _hits[(who, request.url.path)]
        now = time.monotonic()
        while bucket and now - bucket[0] > window:
            bucket.popleft()
        if len(bucket) >= allowed:
            return JSONResponse(
                status_code=429,
                content={"detail": "Too many attempts. Wait a few minutes and try again."},
            )
        bucket.append(now)
    return await call_next(request)

def _scrub(message: str) -> str | None:
    """The message, or None when it must not be shown to a client."""
    for marker in ("sk-ant-", "xkeysib-", "xsmtpsib-", "api-subscription-key",
                   "Bearer ", "x-api-key", "GOCSPX-"):
        if marker in message:
            return None
    return message


@app.exception_handler(HTTPException)
async def scrubbed_http_error(request: Request, exc: HTTPException):
    """Every credential-adjacent message in this codebase is an HTTPException.

    This was an http middleware, which cannot work: Starlette turns an
    HTTPException into a response inside call_next, so an outer middleware
    never sees one. It fired only on unhandled exceptions -- the case the code
    says it does not expect -- and so guarded a door nothing walked through.
    """
    detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
    safe = _scrub(detail)
    if safe is None:
        log.error("%s detail withheld: it contained a credential", exc.status_code)
        safe = "Something went wrong talking to an upstream service."
    return JSONResponse(status_code=exc.status_code, content={"detail": safe},
                        headers=getattr(exc, "headers", None))


@app.exception_handler(Exception)
async def unhandled_error(request: Request, exc: Exception):
    log.exception("unhandled %s", type(exc).__name__)
    return JSONResponse(status_code=500, content={"detail": "Something went wrong."})

app.include_router(auth_routes.router)
app.include_router(google.router)
app.include_router(settings_api.router)
app.include_router(library.router)
app.include_router(reader.router)

def _asset_version() -> str:
    """A short digest of the stylesheet, used to version its URL.

    Revalidation headers are not enough on their own. A browser holding an old
    base.css alongside new markup renders a hybrid -- which is how the new
    wordmark first appeared wearing the old stylesheet's rules. Changing the
    URL when the bytes change makes a stale copy unreachable rather than
    merely discouraged.
    """
    css = os.path.join(STATIC_DIR, "base.css")
    return hashlib.sha256(pathlib.Path(css).read_bytes()).hexdigest()[:10]

_INCLUDE = re.compile(r"<!--#include (?P<name>[a-z]+)(?P<args>[^>]*?)-->")
_ARG = re.compile(r'([a-z]+)="([^"]*)"')

def _expand(html: str) -> str:
    """Resolve <!--#include name key="value"--> against templates/name.html.

    There is no build step and no template engine, but the fonts, the stylesheet
    link and the wordmark were copied into six pages, and a wordmark that lives
    in six places is a rename waiting to go wrong -- it already did once. This
    is the smallest thing that fixes that: substitution happens here, so the
    files on disk stay plain HTML and the pages stay static assets.

    One pass, so a fragment cannot include another. Values come from the source
    files rather than from a request, so they are interpolated as written.
    """
    def resolve(match: re.Match) -> str:
        fragment = pathlib.Path(TEMPLATE_DIR, match["name"] + ".html").read_text()
        args = dict(_ARG.findall(match["args"]))
        return string.Template(fragment).safe_substitute(args).strip()

    return _INCLUDE.sub(resolve, html)

def _page(name: str) -> HTMLResponse:
    html = _expand(pathlib.Path(os.path.join(STATIC_DIR, name)).read_text())
    html = html.replace("/static/base.css", f"/static/base.css?v={_asset_version()}")
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})

@app.get("/")
async def root():
    return _page("library.html")

@app.get("/login")
async def login_page():
    return _page("login.html")

@app.get("/signup")
async def signup_page():
    return _page("login.html")

@app.get("/library")
async def library_page():
    return _page("library.html")

@app.get("/settings")
async def settings_page():
    return _page("settings.html")

@app.get("/verify")
async def verify_page():
    return _page("verify.html")

@app.get("/reset")
async def reset_page():
    return _page("reset.html")

@app.get("/privacy")
async def privacy_page():
    return _page("privacy.html")

@app.get("/terms")
async def terms_page():
    return _page("terms.html")

@app.get("/reader/{doc_id}")
async def reader_page(doc_id: str):
    return _page("index.html")

@app.get("/api/languages")
async def languages():
    """What a paper can be narrated in.

    Served rather than hardcoded in the page, so the dropdown and the set the
    upload endpoint validates against can never disagree.
    """
    return {"languages": [{"code": code, "name": name, "native": native}
                          for code, (name, native, _) in LANGUAGES.items()]}

@app.get("/api/health")
async def health():
    """Up, and configured?

    Booleans only. A health endpoint is usually the least protected thing on a
    server and must never leak a credential -- or, here, tell an unauthenticated
    caller anything about who has accounts.
    """
    return {
        "ok": True,
        "secret_configured": bool(APP_SECRET_KEY),
        "google_enabled": bool(GOOGLE_CLIENT_ID),
        "mail_configured": MAIL_CONFIGURED,
    }

class RevalidatingStatic(StaticFiles):
    """Assets, revalidated -- and never a page.

    Stylesheets and scripts here are referenced without a version in their
    filename, so a cached copy would otherwise outlive the deploy that changed
    it. Revalidation costs one conditional request and returns 304.

    The .html files in this directory are sources, not documents: their includes
    are resolved by _page() on the way out. Serving one directly would answer a
    second URL for every page with a copy that has no stylesheet and no wordmark,
    and it would fail silently, because an unresolved include renders as nothing.
    """

    async def get_response(self, path: str, scope):
        if path.endswith(".html"):
            raise StarletteHTTPException(status_code=404)
        return await super().get_response(path, scope)

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response

app.mount("/static", RevalidatingStatic(directory=STATIC_DIR), name="static")

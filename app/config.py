"""Configuration and tuned constants."""

import os

from dotenv import load_dotenv

load_dotenv()

_DEFAULT_DB = "postgresql+psycopg://paper:paper@localhost:5432/audiobook_listener"

def _with_driver(url: str) -> str:
    """Force the psycopg driver onto a URL that did not name one.

    Managed Postgres hands out `postgresql://...`, which SQLAlchemy resolves to
    psycopg2 -- a driver this application does not install and could not use
    anyway, since the engine is async. The failure is an import error at
    startup, some distance from the setting that caused it.
    """
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url

DATABASE_URL = _with_driver(os.getenv("DATABASE_URL", _DEFAULT_DB))

APP_SECRET_KEY = os.getenv("APP_SECRET_KEY", "")
# An empty or placeholder secret means every stored API key is encrypted with a
# per-process key that dies at restart, and users are told their key "changed"
# when it did not. Refuse to start instead.
if APP_SECRET_KEY in ("", "change-me") and \
        os.getenv("ALLOW_EPHEMERAL_SECRET", "").lower() != "true":
    raise RuntimeError(
        "APP_SECRET_KEY is unset or still the example value. Set it, or set "
        "ALLOW_EPHEMERAL_SECRET=true to accept keys that stop decrypting on "
        "restart.")
SESSION_COOKIE = "pl_session"
SESSION_DAYS = 30
# Defaults to on. A deployment that forgets to set it gets the safe answer;
# local http development is the case that has to opt out.
# Number of proxies in front of this server. 0 means the peer address is the
# client. Anything else means X-Forwarded-For's last N entries were written by
# infrastructure we control, and the entry before them is the client. Guessing
# either way is wrong: trust the header with no proxy and any client can forge
# its bucket; ignore it behind one and every user shares the proxy's.
TRUSTED_PROXIES = int(os.getenv("TRUSTED_PROXIES", "0"))
WORKER_IN_PROCESS = os.getenv("WORKER_IN_PROCESS", "true").lower() == "true"
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "true").lower() == "true"

# Render injects these. They are the two values the platform knows and the
# repository cannot: the hostname is only assigned when the service is created.
# Reading them turns the two settings below from a manual step into a default,
# which matters because forgetting either is quiet -- an unset ALLOWED_HOSTS
# refuses every request, and an unset PUBLIC_BASE_URL puts the Host header back
# in emailed links. An explicit value still wins, which is what a custom domain
# needs.
_PLATFORM_HOST = os.getenv("RENDER_EXTERNAL_HOSTNAME", "")
_PLATFORM_URL = os.getenv("RENDER_EXTERNAL_URL", "")

# The origin used to build verification and reset links. Falling back to the
# request's Host header lets an attacker request a reset for someone else and
# have the genuine mail point the token at a host they control.
PUBLIC_BASE_URL = (os.getenv("PUBLIC_BASE_URL") or _PLATFORM_URL).rstrip("/")
ALLOWED_HOSTS = [h.strip() for h in
                 (os.getenv("ALLOWED_HOSTS") or _PLATFORM_HOST
                  or "localhost,127.0.0.1").split(",") if h.strip()]

GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")
# Google compares this byte for byte against the value registered in the console
# and refuses the exchange on any difference, so it is derived from the origin
# rather than typed a second time. The path is this application's own route.
GOOGLE_REDIRECT_URI = (os.getenv("GOOGLE_REDIRECT_URI")
                       or f"{PUBLIC_BASE_URL or 'http://localhost:8000'}"
                          "/api/auth/google/callback")

OTEL_SERVICE_NAME = os.getenv("OTEL_SERVICE_NAME", "talkit")
OTEL_ENDPOINT = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "")
OTEL_CONSOLE = os.getenv("OTEL_CONSOLE", "false").lower() == "true"

BREVO_API_KEY = os.getenv("BREVO_API_KEY", "")
MAIL_FROM = os.getenv("MAIL_FROM", "")
MAIL_CONFIGURED = bool(BREVO_API_KEY and MAIL_FROM)

SARVAM_BASE = "https://api.sarvam.ai"

TTS_MODEL = os.getenv("TTS_MODEL", "bulbul:v3")

TTS_SPEAKER = os.getenv("TTS_SPEAKER", "ritu")
TTS_LANGUAGE = os.getenv("TTS_LANGUAGE", "en-IN")
STT_MODEL = os.getenv("STT_MODEL", "saaras:v3")
SARVAM_CHAT_MODEL = os.getenv("CHAT_MODEL", "sarvam-105b")

CLAUDE_MODEL_DEFAULT = "claude-opus-5"
CLAUDE_MODELS = ["claude-opus-5", "claude-sonnet-5", "claude-haiku-4-5"]

CLAUDE_MAX_TOKENS = 16000
CLAUDE_BATCH_CHARS = 8000

CHUNK_TARGET = 700
MAX_DOC_CHARS = 60000
# Refused before the body is read. A paper is well under this; the cap exists
# so one request cannot exhaust memory and take the in-process worker with it.
MAX_UPLOAD_BYTES = 25 * 1024 * 1024

CLEAN_BATCH_CHARS = 1600
CLEAN_CONCURRENCY = 6
CLEAN_MAX_SPLITS = 2
CLEAN_MIN_SPLIT_CHARS = 300
HINGLISH_BATCH_CHARS = 1100

CHAT_MAX_TOKENS_CEILING = 4096
CLEAN_MAX_TOKENS = 4096
ANSWER_MAX_TOKENS = 3000

CLEAN_TIMEOUT = 120
CLEAN_RETRIES = 1

LANGUAGES = {
    "en":       ("English",  "English",  "en-IN"),
    "hi":       ("Hindi",    "\u0939\u093f\u0928\u094d\u0926\u0940",  "hi-IN"),
    "kn":       ("Kannada",  "\u0c95\u0ca8\u0ccd\u0ca8\u0ca1",   "kn-IN"),

    "hinglish": ("Hinglish", "Hinglish", "hi-IN"),
}
LANG_TTS_CODE = {code: spec[2] for code, spec in LANGUAGES.items()}

RATE_LIMIT_AUTH = (10, 300)
RATE_LIMIT_UPLOAD = (5, 3600)

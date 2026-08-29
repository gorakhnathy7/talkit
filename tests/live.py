"""Shared plumbing for the live suites. Not collected by pytest.

These suites spend real API credits, so they are not in CI. They also need a
real signed-in account now, which the pre-auth versions of these files did not:
every reader endpoint is behind a verified session with a stored Sarvam key.

    export VERIFY_EMAIL=you@example.com
    export VERIFY_PASSWORD=...
    .venv/bin/python tests/verify_api.py
"""

import io
import os
import sys
import time

import httpx

BASE = os.getenv("VERIFY_BASE", "http://127.0.0.1:8000")
EMAIL = os.getenv("VERIFY_EMAIL", "")
PASSWORD = os.getenv("VERIFY_PASSWORD", "")

def die(msg: str) -> None:
    print(f"\033[31m{msg}\033[0m")
    sys.exit(1)

def session() -> httpx.Client:
    """A signed-in client, or a clear explanation of what is missing."""
    if not (EMAIL and PASSWORD):
        die("set VERIFY_EMAIL and VERIFY_PASSWORD to an account on this server")

    c = httpx.Client(base_url=BASE, timeout=120, follow_redirects=True)
    r = c.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD})
    if r.status_code != 200:
        die(f"login failed ({r.status_code}): {r.text[:200]}")
    me = c.get("/api/auth/me").json()
    if not me.get("email_verified"):
        die(f"{EMAIL} is not verified; these endpoints are gated on it")
    if not (me.get("keys") or {}).get("sarvam"):
        die(f"{EMAIL} has no Sarvam key stored; add one in settings")
    print(f"     signed in as {me['email']}")
    return c

def upload_and_wait(c: httpx.Client, pdf: bytes, *, clean="true", lang="en",
                    timeout=900) -> dict:
    """Upload, then poll until the worker finishes. Returns the reader payload.

    Upload returns 202 now: it queues the paper and a worker cleans it. Holding
    one request open for the three minutes that takes is exactly what this
    stopped doing.
    """
    r = c.post("/api/documents",
               files={"file": ("paper.pdf", io.BytesIO(pdf), "application/pdf")},
               data={"clean": clean, "lang": lang})
    if r.status_code != 202:
        die(f"upload returned {r.status_code}, expected 202: {r.text[:300]}")
    job = r.json()
    doc_id = job["doc_id"]
    if job.get("duplicate"):
        print(f"     already uploaded, reusing {doc_id}")

    started = time.monotonic()
    last = -1
    while time.monotonic() - started < timeout:
        st = c.get(f"/api/documents/{doc_id}/status").json()
        if st["status"] == "ready":
            print(f"     ready in {time.monotonic() - started:.0f}s")
            break
        if st["status"] == "failed":
            die(f"preparing failed: {st.get('error')}")
        if st["done"] != last:
            last = st["done"]
            print(f"     {st['done']}/{st['total']} sections "
                  f"({time.monotonic() - started:.0f}s)")
        time.sleep(2)
    else:
        die(f"still {st['status']} after {timeout}s")

    doc = c.get(f"/api/documents/{doc_id}").json()
    doc["doc_id"] = doc_id
    return doc

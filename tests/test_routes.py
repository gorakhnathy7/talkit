"""HTTP-level tests.

Everything else in the suite tests functions. These test the app as something
that answers requests, which is where the invariants PLAN.md calls
architectural actually have to hold: 401 without a session, 404 rather than 403
for someone else's paper, and a stored key that no response ever contains.
"""

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select

from app.crypto import encrypt_key
from app.db import SessionLocal
from app.main import app
from app.models import Credential, Document, Session as SessionRow, User


@pytest_asyncio.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c
    async with SessionLocal() as db:
        await db.execute(delete(User))
        await db.commit()


async def _account(email="a@example.com", verified=True, key=True):
    async with SessionLocal() as db:
        user = User(email=email, email_verified=verified, text_provider="sarvam")
        db.add(user)
        await db.flush()
        if key:
            db.add(Credential(user_id=user.id, provider="sarvam",
                              encrypted_key=encrypt_key("sk-secret-value-1234"),
                              key_hint="1234"))
        await db.commit()
        return user.id


async def _sign_in(client, user_id):
    """Attach a real session cookie, the way issue_session would."""
    from fastapi import Response

    from app.auth.security import issue_session
    async with SessionLocal() as db:
        user = await db.get(User, user_id)
        response = Response()
        await issue_session(db, user, response)
    cookie = response.headers["set-cookie"].split(";")[0].split("=", 1)
    client.cookies.set(cookie[0], cookie[1])


@pytest.mark.asyncio
async def test_endpoints_refuse_an_anonymous_caller(client):
    for method, path in [("get", "/api/documents"), ("get", "/api/settings"),
                         ("post", "/api/documents"), ("get", "/api/documents/x/status"),
                         ("post", "/api/ask")]:
        r = await getattr(client, method)(path)
        assert r.status_code == 401, f"{method.upper()} {path} -> {r.status_code}"


@pytest.mark.asyncio
async def test_health_is_open_and_leaks_no_values(client):
    r = await client.get("/api/health")
    assert r.status_code == 200
    assert set(r.json()) == {"ok", "secret_configured", "google_enabled",
                             "mail_configured"}
    assert all(isinstance(v, bool) for v in r.json().values())


@pytest.mark.asyncio
async def test_a_stored_key_is_never_in_a_response(client):
    """settings.py states this as an invariant and nothing enforced it."""
    user_id = await _account()
    await _sign_in(client, user_id)

    r = await client.get("/api/settings")
    assert r.status_code == 200
    assert "sk-secret-value-1234" not in r.text
    assert "1234" in r.text, "the hint should still be shown"

    r = await client.get("/api/auth/me")
    assert "sk-secret-value-1234" not in r.text


@pytest.mark.asyncio
async def test_another_users_paper_is_404_not_403(client):
    """403 would confirm the document exists, which is the leak this avoids."""
    owner = await _account("owner@example.com")
    async with SessionLocal() as db:
        doc = Document(user_id=owner, title="theirs", raw_text="x", lang="en",
                       status="ready", content_hash="h", clean=True)
        db.add(doc)
        await db.commit()
        doc_id = doc.id

    intruder = await _account("intruder@example.com")
    await _sign_in(client, intruder)

    for path in (f"/api/documents/{doc_id}", f"/api/documents/{doc_id}/status"):
        r = await client.get(path)
        assert r.status_code == 404, f"{path} -> {r.status_code}"
        assert "theirs" not in r.text


@pytest.mark.asyncio
async def test_an_unverified_account_cannot_spend_money(client):
    user_id = await _account("unverified@example.com", verified=False)
    await _sign_in(client, user_id)
    r = await client.post("/api/ask", json={"doc_id": "x", "question": "y"})
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_login_does_not_reveal_whether_an_account_exists(client):
    await _account("real@example.com")
    a = await client.post("/api/auth/login",
                          json={"email": "real@example.com", "password": "wrong-one"})
    b = await client.post("/api/auth/login",
                          json={"email": "nobody@example.com", "password": "wrong-one"})
    assert a.status_code == b.status_code == 401
    assert a.json() == b.json()


@pytest.mark.asyncio
async def test_a_forged_host_is_rejected_but_the_health_check_is_not(client):
    """Two requirements that pull against each other.

    A forged Host reaches request.base_url, which is what an emailed link falls
    back to -- so unknown hosts are refused. But a platform health probe arrives
    at an internal address carrying whatever Host the load balancer used, and
    answering 400 there reads as a dead instance: the platform then restarts a
    working application forever. /api/health is the one exemption.
    """
    r = await client.get("/login", headers={"host": "attacker.tld"})
    assert r.status_code == 400

    r = await client.get("/api/health", headers={"host": "10.0.0.7"})
    assert r.status_code == 200


@pytest.mark.asyncio
async def test_a_paper_can_be_deleted_and_only_by_its_owner(client):
    """This route was silently removed by a refactor and nothing noticed,
    because no test asked the app whether it still answered."""
    owner = await _account("owner2@example.com")
    async with SessionLocal() as db:
        doc = Document(user_id=owner, title="mine", raw_text="x", lang="en",
                       status="ready", content_hash="h2", clean=True)
        db.add(doc)
        await db.commit()
        doc_id = doc.id

    intruder = await _account("intruder2@example.com")
    await _sign_in(client, intruder)
    assert (await client.delete(f"/api/documents/{doc_id}")).status_code == 404

    client.cookies.clear()
    await _sign_in(client, owner)
    assert (await client.delete(f"/api/documents/{doc_id}")).status_code == 200

    async with SessionLocal() as db:
        assert await db.get(Document, doc_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/", "/login", "/library", "/settings",
                                  "/verify", "/reset", "/privacy", "/terms",
                                  "/reader/anything"])
async def test_every_page_renders_its_includes(client, path):
    """A page that ships an unresolved include shows the comment, not the header.

    The failure is silent in the browser -- an HTML comment renders as nothing,
    so a mistyped name or a missing fragment costs the wordmark and the
    stylesheet with no error anywhere.
    """
    r = await client.get(path)
    assert r.status_code == 200
    assert "#include" not in r.text
    assert 'class="brand"' in r.text
    assert "/static/base.css?v=" in r.text


@pytest.mark.asyncio
async def test_a_page_source_is_not_served_as_a_page(client):
    """/static/login.html would be a second URL for the sign-in page, serving the
    unresolved source: no stylesheet, no wordmark, and no error to say so.
    """
    assert (await client.get("/static/login.html")).status_code == 404
    assert (await client.get("/static/base.css")).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/", "/login", "/library", "/settings", "/verify",
                                  "/reset", "/privacy", "/terms", "/reader/anything"])
async def test_the_wordmark_carries_no_tagline(client, path):
    """It was removed from one file. This asserts that one file is the only place
    it was, which is the claim the include mechanism exists to make true.
    """
    r = await client.get(path)
    assert "interactive audio book listener" not in r.text.lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/privacy", "/terms", "/reset", "/verify"])
async def test_a_page_with_no_nav_still_offers_a_way_back(client, path):
    """These four have a header and nothing in it but the wordmark, so without
    this the only exit is the browser's own back button.
    """
    r = await client.get(path)
    assert 'class="back"' in r.text


@pytest.mark.asyncio
async def test_deleting_an_account_needs_more_than_the_session(client):
    """A borrowed browser already has the session. It does not have the
    password, and this cannot be undone.
    """
    from app.auth.security import hash_password

    async with SessionLocal() as db:
        user = User(email="leaving@example.com", email_verified=True,
                    password_hash=hash_password("correct-horse-battery"))
        db.add(user)
        await db.flush()
        db.add(Credential(user_id=user.id, provider="sarvam",
                          encrypted_key=encrypt_key("sk-secret-value-1234"),
                          key_hint="1234"))
        db.add(Document(user_id=user.id, title="p", raw_text="x", lang="en",
                        status="ready", content_hash="d", clean=True))
        await db.commit()
        user_id = user.id
    await _sign_in(client, user_id)

    r = await client.request("DELETE", "/api/settings/account",
                             json={"password": "not-the-password"})
    assert r.status_code == 403
    async with SessionLocal() as db:
        assert await db.get(User, user_id) is not None

    r = await client.request("DELETE", "/api/settings/account",
                             json={"password": "correct-horse-battery"})
    assert r.status_code == 204

    async with SessionLocal() as db:
        assert await db.get(User, user_id) is None
        # Everything that referenced the user went with it, in one statement.
        assert await db.scalar(select(func.count()).select_from(Credential)) == 0
        assert await db.scalar(select(func.count()).select_from(Document)) == 0
        assert await db.scalar(select(func.count()).select_from(SessionRow)) == 0

    # And the cookie no longer opens anything.
    assert (await client.get("/api/documents")).status_code == 401


@pytest.mark.asyncio
async def test_an_account_with_no_password_confirms_with_its_email(client):
    """Google-only accounts have no password to ask for."""
    async with SessionLocal() as db:
        user = User(email="google-only@example.com", email_verified=True)
        db.add(user)
        await db.commit()
        user_id = user.id
    await _sign_in(client, user_id)

    r = await client.request("DELETE", "/api/settings/account",
                             json={"email": "someone-else@example.com"})
    assert r.status_code == 403

    r = await client.request("DELETE", "/api/settings/account",
                             json={"email": "GOOGLE-ONLY@example.com"})
    assert r.status_code == 204
    async with SessionLocal() as db:
        assert await db.get(User, user_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("purpose,path,extra", [
    ("verify", "/api/auth/verify", {}),
    ("reset", "/api/auth/reset", {"password": "a-brand-new-password"}),
])
async def test_a_token_link_completes_and_clears_every_session(
        client, purpose, path, extra):
    """Both handlers delete every session for the user, and both referenced
    names the module never imported. Nothing exercised either one, so they
    returned 500 in production and the suite stayed green.
    """
    from app.auth import mailer
    from app.auth.security import hash_password
    from app.models import Session as SessionRow

    async with SessionLocal() as db:
        user = User(email="token@example.com", email_verified=False,
                    password_hash=hash_password("the-old-password"))
        db.add(user)
        await db.flush()
        user_id = user.id
        await db.commit()
        token = await mailer.issue_token(db, user_id, purpose)
    await _sign_in(client, user_id)

    r = await client.post(path, json={"token": token, **extra})
    assert r.status_code == 200, r.text

    async with SessionLocal() as db:
        assert await db.scalar(
            select(func.count()).select_from(SessionRow)
            .where(SessionRow.user_id == user_id)) == 0

    # A single-use link stays used.
    assert (await client.post(path, json={"token": token, **extra})).status_code == 400


@pytest.mark.asyncio
async def test_changing_a_password_signs_out_the_other_sessions(client):
    from app.auth.security import hash_password
    from app.models import Session as SessionRow

    async with SessionLocal() as db:
        user = User(email="changer@example.com", email_verified=True,
                    password_hash=hash_password("the-old-password"))
        db.add(user)
        await db.flush()
        user_id = user.id
        await db.commit()
    await _sign_in(client, user_id)
    await _sign_in(client, user_id)          # a second device

    r = await client.post("/api/auth/password",
                          json={"current_password": "the-old-password",
                                "new_password": "a-brand-new-password"})
    assert r.status_code == 200, r.text

    async with SessionLocal() as db:
        # Only the session reissued to the caller survives.
        assert await db.scalar(
            select(func.count()).select_from(SessionRow)
            .where(SessionRow.user_id == user_id)) == 1

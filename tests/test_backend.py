"""Offline backend tests. No network, no API credits.

The account-linking tests are the ones worth reading. Everything else here is
ordinary unit coverage; those encode a security decision, and a regression in
them is an account takeover rather than a cosmetic bug.
"""

import asyncio
import logging

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.google import link_or_create
from app.auth.security import hash_password, verify_password
from app.crypto import decrypt_key, encrypt_key, key_hint
from app.db import SessionLocal
from app.models import Identity, User
from app.prompts import answer_system
from app.pdf import _looks_like_a_title, _tidy, strip_back_matter
from app.text import batch_text, split_half, strip_citation_markers, to_chunks

def test_key_round_trips():
    secret = "sk-ant-not-a-real-key-0000"
    assert decrypt_key(encrypt_key(secret)) == secret

def test_ciphertext_does_not_contain_the_key():
    secret = "sk-ant-not-a-real-key-0000"
    assert secret not in encrypt_key(secret)

def test_encryption_is_not_deterministic():
    """Two encryptions of the same key must differ.

    A deterministic scheme would let anyone with read access to the table tell
    which users share a key, without decrypting anything.
    """
    secret = "sk-ant-not-a-real-key-0000"
    assert encrypt_key(secret) != encrypt_key(secret)

def test_hint_is_only_the_tail():
    assert key_hint("sk-ant-abcd1234") == "1234"
    assert key_hint("ab") == "****"

def test_password_verifies():
    h = hash_password("a-long-enough-password")
    assert verify_password(h, "a-long-enough-password")
    assert not verify_password(h, "a-long-enough-passwore")

def test_hash_is_not_the_password():
    assert "a-long-enough-password" not in hash_password("a-long-enough-password")

def test_missing_hash_never_authenticates():
    """A Google-only account has no password_hash.

    Returning False rather than raising is what lets the login route treat
    "wrong password" and "this account has no password" identically, so the
    response cannot be used to discover which accounts are Google-only.
    """
    assert not verify_password(None, "anything")
    assert not verify_password("", "anything")

def test_citation_markers_go():
    assert strip_citation_markers("shown in [12].") == "shown in."
    assert strip_citation_markers("as in [3, 4] and [5–8]") == "as in and"

def test_named_brackets_survive():
    """Bracketed prose may be meaningful; only bare numeric runs are citations."""
    assert strip_citation_markers("see [Vaswani]") == "see [Vaswani]"
    assert strip_citation_markers("item [i]") == "item [i]"

def test_back_matter_cut_at_the_heading():
    text = "Body text.\n" * 60 + "References\nSmith et al. 2017\n"
    assert "Smith et al" not in strip_back_matter(text)

def test_references_in_prose_is_not_a_heading():
    """The strictness of that regex is load-bearing: a false positive here
    deletes the rest of the paper."""
    text = "Body.\n" * 40 + "References to earlier work are common in this field.\n" + "More body.\n" * 40
    assert "More body" in strip_back_matter(text)

def test_batches_respect_paragraph_boundaries():
    text = "\n\n".join(["para " + "x" * 100 for _ in range(10)])
    for b in batch_text(text, 300):
        assert not b.startswith("x"), "a batch began mid-paragraph"

def test_split_half_prefers_a_boundary():
    head, tail = split_half("First sentence. Second sentence. Third sentence.")
    assert head.endswith(".") and tail and not tail.startswith(" ")

def test_chunks_drop_extraction_debris():
    assert "1" not in to_chunks("A real sentence here.\n1\nAnother real sentence.")

def test_chunks_stay_near_target():
    script = " ".join(f"Sentence number {i} with some length to it." for i in range(200))
    chunks = to_chunks(script)
    assert chunks and all(len(c) < 1000 for c in chunks)

@pytest_asyncio.fixture
async def db():
    async with SessionLocal() as session:
        yield session
        await session.execute(delete(User))
        await session.commit()

@pytest.mark.asyncio
async def test_new_google_user_is_created(db: AsyncSession):
    user, problem = await link_or_create(db, "sub-1", "fresh@example.com", True)
    assert problem is None
    assert user.email == "fresh@example.com"
    assert user.password_hash is None

    assert user.email_verified is True

@pytest.mark.asyncio
async def test_returning_google_user_is_recognised(db: AsyncSession):
    first, _ = await link_or_create(db, "sub-2", "again@example.com", True)
    second, problem = await link_or_create(db, "sub-2", "again@example.com", True)
    assert problem is None
    assert first.id == second.id, "a second sign-in created a duplicate account"

@pytest.mark.asyncio
async def test_an_existing_account_is_never_absorbed_on_sign_in(db: AsyncSession):
    """Not even when both sides are verified.

    The earlier rule allowed it, and the flag it trusted turned out to be
    settable by an attacker: register someone else's address, and the victim's
    own click on the genuine verification mail marks the squatted account
    verified. Linking has to begin from a session that already proves ownership.
    """
    owner = User(email="both@example.com", password_hash=hash_password("x" * 12),
                 email_verified=True)
    db.add(owner)
    await db.commit()

    user, problem = await link_or_create(db, "sub-3", "both@example.com", True)
    assert user is None
    assert problem == "sign_in_then_link"

    linked = await db.scalar(
        Identity.__table__.select().where(Identity.provider_user_id == "sub-3"))
    assert linked is None

@pytest.mark.asyncio
async def test_unverified_local_account_is_not_absorbed(db: AsyncSession):
    """The takeover this whole design exists to prevent.

    An attacker registers a password account with a victim's address and never
    proves they own it. The victim later signs in with Google. If matching on
    email alone were enough, the attacker's account would absorb the victim's
    identity -- along with their papers and their stored API keys.
    """
    attacker = User(email="victim@example.com",
                    password_hash=hash_password("attacker-password"),
                    email_verified=False)
    db.add(attacker)
    await db.commit()

    user, problem = await link_or_create(db, "sub-4", "victim@example.com", True)
    assert user is None
    assert problem == "sign_in_then_link"

    linked = await db.scalar(
        Identity.__table__.select().where(Identity.provider_user_id == "sub-4"))
    assert linked is None, "an identity was attached despite the refusal"

@pytest.mark.asyncio
async def test_an_unverified_google_side_is_also_refused(db: AsyncSession):
    """Refused for the same reason, whichever side is unverified."""
    owner = User(email="ours@example.com", password_hash=hash_password("y" * 12),
                 email_verified=True)
    db.add(owner)
    await db.commit()

    user, problem = await link_or_create(db, "sub-5", "ours@example.com", False)
    assert user is None
    assert problem == "sign_in_then_link"

def test_mail_falls_back_to_the_log_when_unconfigured(monkeypatch, caplog):
    """No provider must mean a logged link, never a swallowed one.

    This is the path a fresh clone takes. If it ever silently dropped the mail,
    signup would be uncompletable with no visible cause.
    """
    import app.config as config
    from app.auth import mailer

    monkeypatch.setattr(config, "BREVO_API_KEY", "")
    monkeypatch.setattr(config, "MAIL_FROM", "")
    with caplog.at_level(logging.INFO, logger="talkit.auth.mailer"):
        asyncio.run(mailer.send_verification("who@example.com",
                                             "http://x/verify?token=abc"))

    assert "http://x/verify?token=abc" in caplog.text

def test_mail_uses_brevo_when_configured(monkeypatch):
    """And with a provider, it must actually go out rather than to the log."""
    import app.config as config
    from app.auth import mailer

    monkeypatch.setattr(config, "BREVO_API_KEY", "brevo-key")
    monkeypatch.setattr(config, "MAIL_FROM", "noreply@example.com")

    sent = {}

    async def fake_send(api_key, sender, to, subject, html):
        sent.update(api_key=api_key, sender=sender, to=to, html=html)

    monkeypatch.setattr(mailer, "_send", fake_send)
    asyncio.run(mailer.send_reset("who@example.com", "http://x/reset?token=abc"))

    assert sent["to"] == "who@example.com"
    assert sent["sender"] == "noreply@example.com"
    assert "http://x/reset?token=abc" in sent["html"]

async def _doc(db, status="pending", lease=None, batches=2):
    from app.models import Batch, Document
    user = User(email=f"w{id(db)}{status}{lease!r}@example.com", email_verified=True)
    db.add(user)
    await db.flush()
    doc = Document(user_id=user.id, title="t", raw_text="body", lang="en",
                   status=status, lease_until=lease)
    db.add(doc)
    await db.flush()
    db.add_all([Batch(document_id=doc.id, idx=i, raw_text=f"part {i}")
                for i in range(batches)])
    await db.commit()
    return doc

@pytest.mark.asyncio
async def test_claim_returns_nothing_when_idle(db: AsyncSession):
    from app.worker import claim
    assert await claim(db) is None

@pytest.mark.asyncio
async def test_claim_takes_a_pending_document(db: AsyncSession):
    from app.worker import claim
    made = await _doc(db)
    got = await claim(db)
    assert got is not None and got.id == made.id
    assert got.status == "running"
    assert got.attempts == 1

    assert got.lease_until is not None

@pytest.mark.asyncio
async def test_running_work_is_not_claimed_twice(db: AsyncSession):
    """The lease is what stops two workers cleaning the same paper.

    Both would succeed, and the user would pay twice for one upload.
    """
    from app.worker import claim
    await _doc(db)
    first = await claim(db)
    assert first is not None
    assert await claim(db) is None

@pytest.mark.asyncio
async def test_expired_lease_is_reclaimed(db: AsyncSession):
    """A worker killed mid-clean must not strand the paper forever."""
    from datetime import timedelta
    from app.models import utcnow
    from app.worker import claim
    made = await _doc(db, status="running", lease=utcnow() - timedelta(minutes=1))
    got = await claim(db)
    assert got is not None and got.id == made.id
    assert got.attempts == 1

@pytest.mark.asyncio
async def test_progress_counts_finished_batches(db: AsyncSession):
    from sqlalchemy import update as sa_update
    from app.models import Batch
    from app.worker import progress
    doc = await _doc(db, batches=4)
    assert await progress(db, doc.id) == (0, 4)

    one = await db.scalar(select(Batch).where(Batch.document_id == doc.id))
    await db.execute(sa_update(Batch).where(Batch.id == one.id).values(done=True))
    await db.commit()
    assert await progress(db, doc.id) == (1, 4)

def test_zero_width_characters_are_stripped():
    """PDF extraction carries these through and they are invisible in the UI."""
    assert _tidy("​​Attention Is All You Need​") == "Attention Is All You Need"

def test_a_bullet_is_not_a_title():
    """The failure this replaced: a real upload was titled with a body bullet."""
    assert not _looks_like_a_title(_tidy(
        "​●​ Measure: share of answers coming from people who do not"))

def test_a_wrapped_sentence_is_not_a_title():
    assert not _looks_like_a_title("We propose a new architecture, the Transformer,")

def test_a_real_title_survives():
    assert _looks_like_a_title("Attention Is All You Need")
    assert _looks_like_a_title("BERT: Pre-training of Deep Bidirectional Transformers")

def test_preprint_banner_and_numbered_headings_are_rejected():
    assert not _looks_like_a_title("arXiv:1706.03762v5 [cs.CL] 2 Aug 2023")
    assert not _looks_like_a_title("1. Introduction")

def test_every_language_maps_to_a_code_bulbul_accepts():
    """The eleven bulbul:v3 accepts. A code outside this set fails at synthesis,
    minutes after the upload that chose it, where the cause is unguessable."""
    from app.config import LANG_TTS_CODE
    allowed = {"bn-IN", "en-IN", "gu-IN", "hi-IN", "kn-IN", "ml-IN",
               "mr-IN", "od-IN", "pa-IN", "ta-IN", "te-IN"}
    assert set(LANG_TTS_CODE.values()) <= allowed

def test_only_verified_languages_are_offered():
    """The set shrank on purpose: the others were offered before any paper had
    been narrated in them, and it turned out they did not work."""
    from app.config import LANGUAGES
    assert set(LANGUAGES) == {"en", "hi", "kn", "hinglish"}

def test_hinglish_and_hindi_share_a_voice_but_not_a_prompt():
    """Hinglish is romanised Hindi, so it needs hi-IN prosody and its own
    instructions. Collapsing them would narrate Latin text as if it were
    Devanagari, or emit Devanagari where the point was Latin."""
    from app.config import LANG_TTS_CODE
    from app.prompts import clean_system
    assert LANG_TTS_CODE["hinglish"] == LANG_TTS_CODE["hi"] == "hi-IN"
    assert clean_system("hinglish") != clean_system("hi")

def test_each_language_names_itself_in_its_prompt():
    from app.config import LANGUAGES
    from app.prompts import clean_system
    for code, (name, _, _) in LANGUAGES.items():
        if code in ("en", "hinglish"):
            continue
        assert name in clean_system(code), f"{code} prompt does not name {name}"
        assert name in answer_system(code)

def test_unknown_language_falls_back_to_english():
    """upload validates against LANGUAGES, but the prompt layer must not raise
    if anything ever slips past."""
    from app.prompts import clean_system
    assert clean_system("klingon") is not None

def test_translation_gets_a_smaller_batch_on_sarvam():
    """Reasoning scales with the work, and Sarvam's ceiling is not negotiable.

    Asked of the provider rather than of a helper switching on provider.label,
    which is a display string rendered in the library.
    """
    from app.config import CLEAN_BATCH_CHARS, CLAUDE_BATCH_CHARS, HINGLISH_BATCH_CHARS
    from app.providers import text_provider

    sarvam = text_provider("sarvam", "k", None)
    assert sarvam.batch_chars_for("en") == CLEAN_BATCH_CHARS
    for code in ("hinglish", "hi", "kn"):
        assert sarvam.batch_chars_for(code) == HINGLISH_BATCH_CHARS

    # Claude has no such ceiling, so its batch does not bend for the harder task.
    claude = text_provider("claude", "k", None)
    assert claude.batch_chars_for("hi") == CLAUDE_BATCH_CHARS

@pytest.mark.asyncio
async def test_same_paper_in_another_language_is_not_a_duplicate(db: AsyncSession):
    """The bug this replaced: uploads deduped on the file's bytes alone, so
    asking for a paper in Hindi handed back the English one already on file and
    every language looked like it silently defaulted to English."""
    from sqlalchemy import select as sa_select
    from app.models import Document

    user = User(email="dupe@example.com", email_verified=True)
    db.add(user)
    await db.flush()
    for lang in ("en", "hi"):
        db.add(Document(user_id=user.id, title="t", raw_text="body", lang=lang,
                        status="ready", content_hash="samehash", clean=True))
    await db.commit()

    hindi = await db.scalar(sa_select(Document).where(
        Document.user_id == user.id, Document.content_hash == "samehash",
        Document.lang == "hi", Document.clean.is_(True),
        Document.status != "failed"))
    assert hindi is not None and hindi.lang == "hi"

    both = (await db.scalars(sa_select(Document).where(
        Document.content_hash == "samehash"))).all()
    assert len(both) == 2, "the same paper in two languages must be two documents"

def test_an_oversized_paragraph_is_split_not_shipped_whole():
    """A PDF whose text layer uses single newlines arrives as one huge
    paragraph. Sending that intact means one batch several times the intended
    size against a fixed token ceiling: it overruns, halves and retries, and
    the whole paper becomes a single unit of work with no progress to show.
    """
    wall = " ".join(f"Sentence number {i} carrying some length." for i in range(200))
    assert "\n\n" not in wall
    batches = batch_text(wall, 1100)
    assert len(batches) > 1, "one paragraph became one batch"
    assert all(len(b) <= 1400 for b in batches), [len(b) for b in batches]

def test_text_with_no_boundaries_at_all_still_terminates():
    """No sentence ends, no blank lines -- the recursion must not run away."""
    assert batch_text("x" * 5000, 500)


async def _seed_doc(db, batches=3, clean=True):
    from app.crypto import encrypt_key
    from app.models import Batch, Credential, Document
    u = User(email=f"w{batches}{clean}@example.com", email_verified=True,
             text_provider="sarvam")
    db.add(u)
    await db.flush()
    db.add(Credential(user_id=u.id, provider="sarvam",
                      encrypted_key=encrypt_key("k"), key_hint="kkkk"))
    d = Document(user_id=u.id, title="t", raw_text="body", lang="en",
                 status="pending", clean=clean, content_hash=f"h{batches}{clean}")
    db.add(d)
    await db.flush()
    db.add_all([Batch(document_id=d.id, idx=i, raw_text=f"Para {i}. " + "word " * 40)
                for i in range(batches)])
    await db.commit()
    return d.id


class _FakeProvider:
    label, model, batch_chars = "Sarvam", "sarvam-105b", 1600

    async def complete(self, system, user, max_tokens, client=None):
        await asyncio.sleep(0.02)
        return user.upper()


@pytest.mark.asyncio
async def test_many_batches_do_not_collide_on_one_session(db: AsyncSession,
                                                          monkeypatch):
    """Every batch used to share the session claim() loaded the document into.

    AsyncSession is not safe for concurrent use, so two batches returning in the
    same event-loop tick raised IllegalStateChangeError, gather cancelled the
    rest, and the whole document failed. Twelve batches reproduces it reliably.
    """
    from app.models import Document
    import app.worker as worker

    doc_id = await _seed_doc(db, batches=12)
    monkeypatch.setattr(worker, "_provider_for",
                        lambda db_, user: asyncio.sleep(0, result=_FakeProvider()))
    assert await worker.tick() is True

    doc = await db.get(Document, doc_id)
    await db.refresh(doc)
    assert doc.status == "ready", doc.error
    done, total = await worker.progress(db, doc_id)
    assert done == total == 12


@pytest.mark.asyncio
async def test_a_failing_document_records_why(db: AsyncSession, monkeypatch):
    """The failure handler used to raise before it could record anything.

    rollback() expires every attribute on the document, so reading doc.attempts
    afterwards triggered a lazy refresh outside greenlet context and raised
    MissingGreenlet -- leaving the row stuck in 'running' with a null error,
    reclaimed every ten minutes, billing the user's key forever.
    """
    from app.models import Document
    import app.worker as worker

    doc_id = await _seed_doc(db, batches=2)

    async def boom(db_, user):
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(worker, "_provider_for", boom)
    assert await worker.tick() is True

    doc = await db.get(Document, doc_id)
    await db.refresh(doc)
    assert doc.status == "pending", "should requeue below the attempt cap"
    assert doc.attempts == 1
    assert "provider exploded" in (doc.error or "")
    # Backoff: not immediately reclaimable, or three attempts burn in one second.
    assert doc.lease_until is not None


def test_a_managed_database_url_gets_the_driver_it_needs():
    """Managed Postgres hands out postgresql:// or postgres://, which SQLAlchemy
    resolves to psycopg2 -- not installed, and synchronous either way.
    """
    from app.config import _with_driver

    assert _with_driver("postgres://u:p@h/d") == "postgresql+psycopg://u:p@h/d"
    assert _with_driver("postgresql://u:p@h/d") == "postgresql+psycopg://u:p@h/d"
    assert _with_driver("postgresql+psycopg://u:p@h/d") == "postgresql+psycopg://u:p@h/d"

    # A hosted database appends its own connection parameters, which belong to
    # the driver and have to survive the rewrite.
    neon = "postgresql://u:p@ep-x.neon.tech/db?sslmode=require&channel_binding=require"
    assert _with_driver(neon) == "postgresql+psycopg://" + neon[len("postgresql://"):]


def test_the_platform_supplies_the_host_the_repository_cannot(monkeypatch):
    """A hostname is assigned when the service is created, so it cannot be in the
    repository. Render exports it; an explicit setting still wins.
    """
    import importlib

    import app.config

    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", "talkit-a1b2.onrender.com")
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://talkit-a1b2.onrender.com")
    monkeypatch.delenv("ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    cfg = importlib.reload(app.config)
    assert cfg.ALLOWED_HOSTS == ["talkit-a1b2.onrender.com"]
    assert cfg.PUBLIC_BASE_URL == "https://talkit-a1b2.onrender.com"

    monkeypatch.setenv("ALLOWED_HOSTS", "talkit.example.com")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://talkit.example.com")
    cfg = importlib.reload(app.config)
    assert cfg.ALLOWED_HOSTS == ["talkit.example.com"]
    assert cfg.PUBLIC_BASE_URL == "https://talkit.example.com"

    monkeypatch.delenv("RENDER_EXTERNAL_HOSTNAME")
    monkeypatch.delenv("RENDER_EXTERNAL_URL")
    monkeypatch.delenv("ALLOWED_HOSTS")
    monkeypatch.delenv("PUBLIC_BASE_URL")
    importlib.reload(app.config)


def test_the_google_callback_follows_the_origin(monkeypatch):
    """Google refuses the exchange on any difference from the registered value,
    so the origin is stated once and the callback is derived from it.
    """
    import importlib

    import app.config

    monkeypatch.delenv("GOOGLE_REDIRECT_URI", raising=False)
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://talkit.onrender.com")
    cfg = importlib.reload(app.config)
    assert cfg.GOOGLE_REDIRECT_URI == \
        "https://talkit.onrender.com/api/auth/google/callback"

    monkeypatch.delenv("PUBLIC_BASE_URL")
    cfg = importlib.reload(app.config)
    assert cfg.GOOGLE_REDIRECT_URI == \
        "http://localhost:8000/api/auth/google/callback"

    monkeypatch.setenv("GOOGLE_REDIRECT_URI", "https://elsewhere/cb")
    cfg = importlib.reload(app.config)
    assert cfg.GOOGLE_REDIRECT_URI == "https://elsewhere/cb"

    monkeypatch.delenv("GOOGLE_REDIRECT_URI")
    importlib.reload(app.config)


@pytest.mark.asyncio
async def test_a_queued_upload_wakes_the_worker_rather_than_waiting_for_it():
    """Without this the document sits until the next poll, and the poll is slow
    on purpose so an idle database can scale to zero.
    """
    from app import worker

    worker._arm()
    waiting = asyncio.create_task(worker._wait_for_work(30))
    await asyncio.sleep(0.05)
    assert not waiting.done()

    worker.wake()
    assert await asyncio.wait_for(waiting, timeout=1) is True


@pytest.mark.asyncio
async def test_an_idle_worker_backs_off_and_stops_somewhere():
    """The ramp is what turns a query every two seconds into long enough quiet
    for a managed database to suspend compute.
    """
    from app import worker

    worker._arm()
    assert await worker._wait_for_work(0.01) is False

    idle, seen = worker.IDLE_SLEEP, []
    for _ in range(20):
        idle = min(idle * 2, worker.MAX_IDLE_SLEEP)
        seen.append(idle)
    assert seen[0] == worker.IDLE_SLEEP * 2
    assert seen[-1] == worker.MAX_IDLE_SLEEP
    assert max(seen) == worker.MAX_IDLE_SLEEP


@pytest.mark.asyncio
async def test_the_wake_flag_survives_a_second_event_loop():
    """An Event built at import time binds to the first loop that awaits it and
    raises on every other one. This is the test that found that.
    """
    from app import worker

    worker._arm()
    assert await worker._wait_for_work(0.01) is False

    def other_loop():
        async def go():
            worker._arm()
            return await worker._wait_for_work(0.01)
        return asyncio.run(go())

    assert await asyncio.to_thread(other_loop) is False

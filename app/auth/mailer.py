"""Outbound mail: address verification and password resets.

Two backends. With BREVO_API_KEY set, mail is sent for real. Without it, the
link is printed to the server log -- which is the right development behaviour
and an explicit, loud failure mode in production rather than a silent one.

Note how little mail this application actually needs: a user who signs in with
Google is already verified by Google, so nothing is sent for them at all. Only
password accounts generate mail.
"""

import logging
import secrets

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from sqlalchemy import update

from app.crypto import hash_token
from app.models import EmailToken, utcnow

log = logging.getLogger("talkit.auth.mailer")

BREVO_ENDPOINT = "https://api.brevo.com/v3/smtp/email"

async def _send(api_key: str, sender: str, to: str, subject: str, html: str) -> None:
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post(
            BREVO_ENDPOINT,
            headers={"api-key": api_key, "content-type": "application/json"},
            json={
                "sender": {"email": sender, "name": "Talkit"},
                "to": [{"email": to}],
                "subject": subject,
                "htmlContent": html,
            },
        )
    if r.status_code >= 300:
        log.error("Brevo returned %s: %s", r.status_code, r.text[:200])

async def issue_token(db: AsyncSession, user_id: str, purpose: str,
                      hours: int = 24) -> str:
    token = secrets.token_urlsafe(32)
    db.add(EmailToken(id=hash_token(token), user_id=user_id, purpose=purpose,
                      expires_at=EmailToken.expiry(hours)))
    await db.commit()
    return token

async def consume_token(db: AsyncSession, token: str, purpose: str) -> str | None:
    """Redeem a token exactly once.

    One conditional UPDATE rather than a read then a write: two requests
    carrying the same token both passed a read-then-check, and the second
    password submitted won.
    """
    result = await db.execute(
        update(EmailToken)
        .where(EmailToken.id == hash_token(token), EmailToken.purpose == purpose,
               EmailToken.used_at.is_(None), EmailToken.expires_at > utcnow())
        .values(used_at=utcnow())
        .returning(EmailToken.user_id))
    row = result.first()
    await db.commit()
    return row[0] if row else None


async def send_verification(email: str, link: str) -> None:
    await _deliver(
        email,
        "Verify your email for Talkit",
        f'<p>Confirm your address to start uploading papers.</p>'
        f'<p><a href="{link}">Verify my email</a></p>'
        f"<p>This link expires in 24 hours.</p>",
        label="verification",
        link=link,
    )

async def send_reset(email: str, link: str) -> None:
    await _deliver(
        email,
        "Reset your Talkit password",
        f'<p>Choose a new password.</p><p><a href="{link}">Reset my password</a></p>'
        f"<p>This link expires in one hour. If you did not ask for it, ignore it.</p>",
        label="password reset",
        link=link,
    )

async def _deliver(to: str, subject: str, html: str, label: str, link: str) -> None:
    from app.config import BREVO_API_KEY, MAIL_FROM

    if BREVO_API_KEY and MAIL_FROM:
        await _send(BREVO_API_KEY, MAIL_FROM, to, subject, html)
        return

    log.info("%s link for %s: %s", label, to, link)

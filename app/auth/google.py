"""Sign in with Google.

The authorization-code flow, server side. The code is exchanged for tokens over
a direct HTTPS call to Google, and the profile is then read from Google's
userinfo endpoint -- so the ID token never has to be signature-verified here.
Transport authenticity is doing that job, which is what makes this short.

The interesting part is not the OAuth dance. It is link_or_create() at the
bottom, and specifically its refusal to link unverified accounts.
"""

import secrets
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import issue_session
from app.config import COOKIE_SECURE, GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, GOOGLE_REDIRECT_URI
from app.db import get_db
from app.models import Identity, User

router = APIRouter(prefix="/api/auth/google", tags=["auth"])

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
USERINFO_URL = "https://www.googleapis.com/oauth2/v3/userinfo"
STATE_COOKIE = "pl_oauth_state"

def configured() -> bool:
    return bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)

@router.get("/start")
async def start():
    """Send the browser to Google."""
    if not configured():
        raise HTTPException(
            status_code=503,
            detail="Google sign-in is not configured on this server.",
        )

    state = secrets.token_urlsafe(24)
    params = {
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": GOOGLE_REDIRECT_URI,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,

        "prompt": "select_account",
    }
    response = RedirectResponse(f"{AUTH_URL}?{urlencode(params)}")
    response.set_cookie(STATE_COOKIE, state, max_age=600, httponly=True,
                        secure=COOKIE_SECURE, samesite="lax", path="/")
    return response

@router.get("/callback")
async def callback(request: Request, code: str = "", state: str = "",
                   error: str = "", db: AsyncSession = Depends(get_db)):
    if error:
        return RedirectResponse(f"/login?error={error}")
    expected = request.cookies.get(STATE_COOKIE)
    if not expected or not secrets.compare_digest(state, expected):
        raise HTTPException(status_code=400, detail="OAuth state mismatch. Start again.")
    if not code:
        raise HTTPException(status_code=400, detail="Google returned no authorization code.")

    async with httpx.AsyncClient(timeout=20) as client:
        token_res = await client.post(TOKEN_URL, data={
            "code": code,
            "client_id": GOOGLE_CLIENT_ID,
            "client_secret": GOOGLE_CLIENT_SECRET,
            "redirect_uri": GOOGLE_REDIRECT_URI,
            "grant_type": "authorization_code",
        })
        if token_res.status_code != 200:
            raise HTTPException(status_code=502,
                                detail=f"Google token exchange failed: {token_res.text[:200]}")
        access_token = token_res.json().get("access_token")
        info_res = await client.get(USERINFO_URL,
                                    headers={"Authorization": f"Bearer {access_token}"})
        if info_res.status_code != 200:
            raise HTTPException(status_code=502, detail="Could not read your Google profile.")

    info = info_res.json()
    subject, email = info.get("sub"), (info.get("email") or "").lower()

    google_verified = bool(info.get("email_verified"))
    if not subject or not email:
        raise HTTPException(status_code=502, detail="Google returned an incomplete profile.")

    user, problem = await link_or_create(db, subject, email, google_verified)
    if problem:
        return RedirectResponse(f"/login?error={problem}")

    response = RedirectResponse("/library")
    await issue_session(db, user, response)
    response.delete_cookie(STATE_COOKIE, path="/")
    return response

async def link_or_create(db: AsyncSession, subject: str, email: str,
                         google_verified: bool) -> tuple[User | None, str | None]:
    """Resolve a Google profile to an account.

    Three cases, and the middle one is the security-critical one.

    1. We have seen this Google account before -> log that user in.

    2. We have not, but some account already uses this email address. Linking
       here is the convenient move and, done naively, an account takeover: an
       attacker registers a password account with a victim's address, never
       proving they own it, and waits. The victim signs in with Google, the
       addresses match, and the attacker's account absorbs the victim's identity
       along with their papers and their stored API keys.

       So: link only when BOTH sides are verified. Google's flag covers its half;
       User.email_verified covers ours. If either is false, refuse and make the
       user sign in the original way and link from settings, where they have
       already proved they control the account.

    3. Nobody has this email -> create an account with no password. It inherits
       Google's verification status, so a Google-verified address arrives already
       verified and never needs a confirmation mail.
    """
    existing = await db.scalar(
        select(Identity).where(Identity.provider == "google",
                               Identity.provider_user_id == subject)
    )
    if existing:
        return await db.get(User, existing.user_id), None

    owner = await db.scalar(select(User).where(User.email == email))
    if owner:
        # Never absorb an existing account here. Both-sides-verified was not a
        # sufficient gate: an attacker can register someone else's address and
        # the victim's own click on the genuine verification mail is what flips
        # the flag, so the rule was checking something the attacker could have
        # set for them. Linking has to start from a session that already proves
        # ownership, which a sign-in callback does not.
        return None, "sign_in_then_link"

    user = User(email=email, email_verified=google_verified, password_hash=None)
    db.add(user)
    await db.flush()
    db.add(Identity(user_id=user.id, provider="google",
                    provider_user_id=subject, email=email))
    await db.commit()
    return user, None

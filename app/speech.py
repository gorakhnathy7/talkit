"""Narration and listening. Always Sarvam -- Anthropic ships no TTS or STT."""

import base64
import io

import httpx
from fastapi import HTTPException
from opentelemetry import trace

from app.config import SARVAM_BASE, STT_MODEL, TTS_LANGUAGE, TTS_MODEL, TTS_SPEAKER

async def synthesize(api_key: str, text: str, pace: float = 1.0,
                     language_code: str | None = None) -> bytes:
    """Text in, WAV bytes out."""

    text = text.strip()[:2400]
    if not text:
        raise HTTPException(status_code=400, detail="No text to speak.")
    trace.get_current_span().set_attributes(
        {"tts.chars": len(text), "tts.model": TTS_MODEL,
         "tts.language": language_code or TTS_LANGUAGE})
    async with httpx.AsyncClient(timeout=120) as client:
        r = await client.post(
            f"{SARVAM_BASE}/text-to-speech",
            headers={"api-subscription-key": api_key,
                     "Content-Type": "application/json"},
            json={
                "text": text,
                "model": TTS_MODEL,
                "speaker": TTS_SPEAKER,
                "language_code": language_code or TTS_LANGUAGE,
                "pace": pace,
            },
        )
    if r.status_code != 200:
        raise HTTPException(status_code=502,
                            detail=f"Bulbul returned {r.status_code}: {r.text[:300]}")
    audios = r.json().get("audios") or []
    if not audios:
        raise HTTPException(status_code=502, detail="Bulbul returned no audio.")

    return base64.b64decode("".join(audios))

async def transcribe(api_key: str, blob: bytes) -> dict:
    """WAV in, transcript out."""

    if len(blob) < 1200:
        trace.get_current_span().set_attribute("stt.outcome", "too_short")
        return {"transcript": "", "language_code": None}
    trace.get_current_span().set_attribute("stt.bytes", len(blob))
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(
            f"{SARVAM_BASE}/speech-to-text",

            headers={"api-subscription-key": api_key},
            files={"file": ("utterance.wav", io.BytesIO(blob), "audio/wav")},

            data={"model": STT_MODEL, "mode": "transcribe"},
        )
    if r.status_code != 200:
        raise HTTPException(status_code=502,
                            detail=f"Saaras returned {r.status_code}: {r.text[:300]}")
    body = r.json()
    return {"transcript": (body.get("transcript") or "").strip(),
            "language_code": body.get("language_code")}

async def validate_sarvam_key(api_key: str) -> tuple[bool, str]:
    """Prove a key works by synthesizing one short word.

    TTS rather than chat: a key that can chat but not synthesize would pass a
    chat-only check and then fail at the first passage.
    """
    try:
        await synthesize(api_key, "OK")
        return True, "Key works."
    except HTTPException as exc:
        return False, str(exc.detail)[:200]
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"[:200]

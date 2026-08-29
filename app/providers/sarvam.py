"""Sarvam as a text provider — sarvam-105b behind the TextProvider interface."""

import re

import httpx
from fastapi import HTTPException

from app.config import (
    CHAT_MAX_TOKENS_CEILING,
    CLEAN_BATCH_CHARS,
    HINGLISH_BATCH_CHARS,
    SARVAM_BASE,
    SARVAM_CHAT_MODEL,
)
from app.providers.base import ChatBudgetExceeded, TextProvider

def strip_think_tags(content: str) -> str:
    """Drop reasoning that leaked out of reasoning_content and into content.

    sarvam-105b intermittently closes its reasoning inside content and restates
    the answer, leaving a literal </think> mid-string. Everything this returns
    is spoken aloud, so a survivor is the narrator saying "less than slash think
    greater than" mid-sentence.
    """
    if "</think>" in content:
        content = content.rsplit("</think>", 1)[1]

    return re.sub(r"</?think>", " ", content).strip()

class SarvamText(TextProvider):
    batch_chars = CLEAN_BATCH_CHARS
    label = "Sarvam"

    def batch_chars_for(self, lang: str) -> int:
        # Translating costs more reasoning than tidying, and reasoning shares
        # this tier's fixed token ceiling with the answer.
        return HINGLISH_BATCH_CHARS if lang != "en" else self.batch_chars

    def __init__(self, api_key: str, model: str | None = None):
        super().__init__(api_key, model or SARVAM_CHAT_MODEL)

    def _headers(self) -> dict:
        return {

            "Authorization": f"Bearer {self.api_key}",
            "api-subscription-key": self.api_key,
            "Content-Type": "application/json",
        }

    async def _chat(self, messages: list, max_tokens: int, temperature: float,
                    client: httpx.AsyncClient | None = None) -> str:
        """Call sarvam-105b. Tries the v1 chat path, falls back to v2."""
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,

            "max_tokens": min(max_tokens, CHAT_MAX_TOKENS_CEILING),
        }
        owns_client = client is None
        client = client or httpx.AsyncClient(timeout=120)
        try:
            last_error = ""
            for path in ("/v1/chat/completions", "/v2/chat/completions"):
                r = await client.post(SARVAM_BASE + path, json=payload,
                                      headers=self._headers())
                if r.status_code == 200:
                    choice = r.json()["choices"][0]

                    content = strip_think_tags(choice["message"].get("content") or "")
                    if content:
                        return content

                    raise ChatBudgetExceeded(
                        status_code=502,
                        detail=(
                            f"{self.model} returned no answer (finish_reason="
                            f"{choice.get('finish_reason')}). The reasoning pass "
                            f"spent the whole {payload['max_tokens']}-token budget "
                            "before it began writing; send it less text at a time."
                        ),
                    )
                last_error = f"{r.status_code} {r.text[:300]}"

                if r.status_code not in (404, 405):
                    break

            raise HTTPException(status_code=502, detail=f"Chat call failed: {last_error}")
        finally:
            if owns_client:
                await client.aclose()

    async def complete(self, system: str, user: str, max_tokens: int,
                       temperature: float = 0.2, client=None) -> str:
        return await self._chat(
            [{"role": "system", "content": system},
             {"role": "user", "content": user}],
            max_tokens, temperature, client,
        )

    async def converse(self, system: str, messages: list[dict],
                       max_tokens: int, temperature: float = 0.3) -> str:
        return await self._chat(
            [{"role": "system", "content": system}] + messages,
            max_tokens, temperature,
        )

    async def validate(self) -> tuple[bool, str]:
        try:
            await self._chat([{"role": "user", "content": "Say OK."}],
                             max_tokens=64, temperature=0.0)
            return True, "Key works."
        except ChatBudgetExceeded:
            return True, "Key works."
        except HTTPException as exc:
            return False, str(exc.detail)[:200]
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"[:200]

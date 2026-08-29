"""Claude as a text provider.

Why this path exists at all: CLEAN_BATCH_CHARS is 1600 solely because Sarvam's
starter tier caps max_tokens at 4096, and on a reasoning model that ceiling is
shared between thinking and the answer. Claude has no such cap, so batches here
are five times larger -- fewer round trips, and the halve-and-retry path almost
never fires.
"""

import anthropic
from fastapi import HTTPException

from app.config import (
    CLAUDE_BATCH_CHARS,
    CLAUDE_MAX_TOKENS,
    CLAUDE_MODEL_DEFAULT,
)
from app.providers.base import ChatBudgetExceeded, TextProvider

class ClaudeText(TextProvider):
    batch_chars = CLAUDE_BATCH_CHARS
    label = "Claude"

    def __init__(self, api_key: str, model: str | None = None):
        super().__init__(api_key, model or CLAUDE_MODEL_DEFAULT)
        self._client = anthropic.AsyncAnthropic(api_key=api_key)

    async def _send(self, system: str, messages: list[dict], max_tokens: int,
                    effort: str) -> str:
        """One request, streamed.

        Streaming rather than a plain create() because max_tokens is high enough
        that a non-streaming request risks an HTTP timeout on a slow batch, and
        the SDK refuses large non-streaming requests outright for that reason.
        get_final_message() gives back the whole response once it lands, so
        nothing downstream has to care that it arrived in pieces.

        Thinking is left on (it is the default on Opus 5) at low effort rather
        than disabled. Disabling it is the cheaper-looking option and it
        reintroduces exactly the bug this codebase already fixed once for
        Sarvam: internal reasoning tags leaking into the visible answer. Here
        that answer goes straight to a text-to-speech voice, so a stray
        <thinking> is the narrator reading a tag out loud.
        """
        try:
            async with self._client.beta.messages.stream(
                model=self.model,
                max_tokens=max_tokens,
                system=system,
                messages=messages,

                output_config={"effort": effort},

                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            ) as stream:
                message = await stream.get_final_message()
        except anthropic.AuthenticationError:
            raise HTTPException(status_code=502, detail="Anthropic rejected that API key.")
        except anthropic.RateLimitError:
            raise HTTPException(status_code=502, detail="Anthropic rate limit reached. Try again shortly.")
        except anthropic.APIStatusError as exc:
            raise HTTPException(status_code=502, detail=f"Anthropic returned {exc.status_code}: {str(exc.message)[:200]}")
        except anthropic.APIConnectionError:
            raise HTTPException(status_code=502, detail="Could not reach Anthropic.")

        if message.stop_reason == "refusal":
            category = getattr(message.stop_details, "category", None)
            raise HTTPException(
                status_code=502,
                detail=f"Claude declined this passage (category: {category}).",
            )
        text = "".join(b.text for b in message.content if b.type == "text").strip()
        if not text:
            raise ChatBudgetExceeded(
                status_code=502,
                detail="Claude spent its budget before writing an answer; "
                       "send it less text at a time.")
        return text

    async def complete(self, system: str, user: str, max_tokens: int,
                       temperature: float = 0.2, client=None) -> str:
        return await self._send(
            system, [{"role": "user", "content": user}],
            max_tokens=max(max_tokens, CLAUDE_MAX_TOKENS), effort="low",
        )

    async def converse(self, system: str, messages: list[dict],
                       max_tokens: int, temperature: float = 0.3) -> str:
        return await self._send(
            system, messages,
            max_tokens=max(max_tokens, CLAUDE_MAX_TOKENS), effort="medium",
        )

    async def validate(self) -> tuple[bool, str]:
        try:
            await self._client.messages.create(
                model=self.model,
                max_tokens=16,
                messages=[{"role": "user", "content": "Say OK."}],
            )
            return True, "Key works."
        except anthropic.AuthenticationError:
            return False, "Anthropic rejected that key."
        except anthropic.PermissionDeniedError:
            return False, f"That key cannot access {self.model}."
        except anthropic.NotFoundError:
            return False, f"Model {self.model} not found for this key."
        except anthropic.APIStatusError as exc:
            return False, f"Anthropic returned {exc.status_code}."
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"[:200]

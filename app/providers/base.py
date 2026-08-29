"""The text-provider interface.

Speech is always Sarvam -- Anthropic ships no TTS or STT -- so only the text
work is pluggable: rewriting the paper into a read-aloud script, and answering
questions about it. Both are plain text tasks, which is why they abstract
cleanly and the speech half does not.

Every method takes the user's own API key. Nothing is cached on the instance
beyond the key itself, so a provider is cheap to construct per request and there
is no cross-user state to leak.
"""

from abc import ABC, abstractmethod

import httpx

from fastapi import HTTPException

class ChatBudgetExceeded(HTTPException):
    """The model reasoned until it ran out of tokens and never wrote an answer.

    Distinct from a transport or auth failure because it is recoverable: the same
    text usually cleans fine once it is split into smaller pieces. The cleaning
    orchestrator catches this specific type and halves the batch; every other
    exception falls back to raw text.
    """

class TextProvider(ABC):
    """One text model, configured with one user's key."""

    batch_chars: int = 1600

    label: str = "unknown"

    def __init__(self, api_key: str, model: str | None = None):
        self.api_key = api_key
        self.model = model

    def batch_chars_for(self, lang: str) -> int:
        """Characters per cleaning batch for this language.

        Lives here rather than in the orchestrator because it is a fact about
        the model's ceiling, not about the text. The default ignores language;
        a provider whose budget tightens when it also has to translate says so.
        """
        return self.batch_chars

    @abstractmethod
    async def complete(self, system: str, user: str, max_tokens: int,
                       temperature: float = 0.2,
                       client: "httpx.AsyncClient | None" = None) -> str:
        """One turn: a system prompt and a user message in, the answer out.

        Used by the cleaning pass, which is stateless per batch.
        """

    @abstractmethod
    async def converse(self, system: str, messages: list[dict],
                       max_tokens: int, temperature: float = 0.3) -> str:
        """A multi-turn exchange. Used by question answering, which carries
        the paper, the current passage, and recent history.
        """

    @abstractmethod
    async def validate(self) -> tuple[bool, str]:
        """Cheapest possible call that proves the key works.

        Returns (ok, message). Called when a key is saved, so a bad key is
        rejected at the settings page rather than three minutes into an upload.
        """

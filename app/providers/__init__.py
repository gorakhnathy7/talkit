"""Provider registry.

Providers are constructed per request from the calling user's own key. There is
no shared instance and no cache, so one user's credential can never be picked up
by another's request.
"""

from app.providers.base import ChatBudgetExceeded, TextProvider
from app.providers.claude import ClaudeText
from app.providers.sarvam import SarvamText

TEXT_PROVIDERS = {"sarvam": SarvamText, "claude": ClaudeText}

def text_provider(name: str, api_key: str, model: str | None = None) -> TextProvider:
    cls = TEXT_PROVIDERS.get(name, SarvamText)
    return cls(api_key, model)

__all__ = ["ChatBudgetExceeded", "TextProvider", "SarvamText", "ClaudeText",
           "TEXT_PROVIDERS", "text_provider"]

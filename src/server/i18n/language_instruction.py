from __future__ import annotations

from typing import Optional

from src.server.i18n.locale_resolver import LocaleResolver


class LanguageInstructionBuilder:
    """Builds concise multilingual response instructions for user-facing LLM calls."""

    @classmethod
    def build(cls, locale: Optional[str]) -> str:
        """Return a system-prompt suffix for non-English locales, empty for English."""
        if LocaleResolver.is_english(locale):
            return ""
        resolved = LocaleResolver.resolve(explicit_locale=locale)
        display_name = LocaleResolver.language_display_name(resolved)
        return (
            f"\n\nRESPONSE LANGUAGE REQUIREMENT:\n"
            f"Reply to the user in {display_name} (locale: {resolved}), unless the "
            f"user explicitly writes their request in a different language (in which "
            f"case match the user's language). Always keep ticker symbols (e.g. "
            f"BTC_USD), exchange IDs, configuration keys, commit hashes, order/run "
            f"IDs, enum codes, and formula expressions verbatim in English."
        )

    @classmethod
    def append_to_prompt(cls, system_prompt: Optional[str], locale: Optional[str]) -> str:
        """Append the language directive to a system prompt when locale is non-English."""
        base = system_prompt or ""
        instruction = cls.build(locale)
        if not instruction:
            return base
        return f"{base}{instruction}"

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Iterator, Optional


class LocaleContext:
    """Thread- and async-safe request locale context."""

    DEFAULT_LOCALE = "en-US"
    _CURRENT: ContextVar[str] = ContextVar("request_locale", default=DEFAULT_LOCALE)

    @classmethod
    def current(cls) -> str:
        """Return the active BCP-47 locale for the current execution context."""
        return cls._CURRENT.get()

    @classmethod
    def set(cls, locale: str) -> Token[str]:
        """Set the active locale and return a reset token."""
        return cls._CURRENT.set(locale)

    @classmethod
    def reset(cls, token: Token[str]) -> None:
        """Restore a previously active locale token."""
        cls._CURRENT.reset(token)

    @classmethod
    @contextmanager
    def scope(cls, locale: str) -> Iterator[str]:
        """Temporarily bind a locale to the current execution context."""
        token = cls._CURRENT.set(locale)
        try:
            yield locale
        finally:
            cls._CURRENT.reset(token)


class LocaleResolver:
    """Parses RFC 9110 Accept-Language headers into supported BCP-47 locales."""

    DEFAULT_LOCALE = "en-US"

    SUPPORTED_LOCALES: tuple[str, ...] = (
        "en-US",
        "en-CA",
        "fr-CA",
        "sv-SE",
        "zh-CN",
        "hi-IN",
        "en-IN",
        "es-ES",
        "de-DE",
        "en-NG",
        "it-IT",
        "ar-SA",
        "ar-AE",
    )

    _CANONICAL_BY_LOWER: dict[str, str] = {
        tag.lower(): tag for tag in SUPPORTED_LOCALES
    }

    _DEFAULT_BY_LANGUAGE: dict[str, str] = {
        "en": "en-US",
        "fr": "fr-CA",
        "sv": "sv-SE",
        "zh": "zh-CN",
        "hi": "hi-IN",
        "es": "es-ES",
        "de": "de-DE",
        "it": "it-IT",
        "ar": "ar-SA",
    }

    _DISPLAY_NAMES: dict[str, str] = {
        "en-US": "English (United States)",
        "en-CA": "English (Canada)",
        "fr-CA": "French (Canada)",
        "sv-SE": "Swedish (Sweden)",
        "zh-CN": "Simplified Chinese (China)",
        "hi-IN": "Hindi (India)",
        "en-IN": "English (India)",
        "es-ES": "Spanish (Spain)",
        "de-DE": "German (Germany)",
        "en-NG": "English (Nigeria)",
        "it-IT": "Italian (Italy)",
        "ar-SA": "Arabic (Saudi Arabia)",
        "ar-AE": "Arabic (United Arab Emirates)",
    }

    @classmethod
    def resolve(
        cls,
        accept_language: Optional[str] = None,
        explicit_locale: Optional[str] = None,
    ) -> str:
        """Resolve an explicit locale or Accept-Language header to a supported tag."""
        if explicit_locale:
            matched = cls._match_tag(explicit_locale)
            if matched is not None:
                return matched

        if accept_language:
            candidates = cls._parse_accept_language(accept_language)
            for tag in candidates:
                matched = cls._match_tag(tag)
                if matched is not None:
                    return matched

        return cls.DEFAULT_LOCALE

    @classmethod
    def is_english(cls, locale: Optional[str]) -> bool:
        """Return True when the given locale is English or unset."""
        if not locale:
            return True
        normalized = locale.strip().lower().replace("_", "-")
        return normalized == "en" or normalized.startswith("en-")

    @classmethod
    def language_display_name(cls, locale: str) -> str:
        """Return the English language and region name for a supported locale."""
        matched = cls._match_tag(locale) or cls.DEFAULT_LOCALE
        return cls._DISPLAY_NAMES[matched]

    @classmethod
    def _match_tag(cls, raw_tag: str) -> Optional[str]:
        cleaned = raw_tag.strip().replace("_", "-")
        if not cleaned or cleaned == "*":
            return None
        lowered = cleaned.lower()
        exact = cls._CANONICAL_BY_LOWER.get(lowered)
        if exact is not None:
            return exact

        # Map common Simplified Chinese script/region variants to zh-CN.
        if lowered.startswith("zh-hans") or lowered == "zh-sg":
            return "zh-CN"

        language = lowered.split("-", 1)[0]
        return cls._DEFAULT_BY_LANGUAGE.get(language)

    @classmethod
    def _parse_accept_language(cls, header: str) -> list[str]:
        weighted: list[tuple[float, int, str]] = []
        for index, part in enumerate(header.split(",")):
            segment = part.strip()
            if not segment:
                continue
            pieces = [piece.strip() for piece in segment.split(";")]
            tag = pieces[0]
            if not tag:
                continue
            quality = cls._extract_quality(pieces[1:])
            if quality <= 0.0:
                continue
            weighted.append((quality, -index, tag))

        weighted.sort(reverse=True)
        return [tag for _, _, tag in weighted]

    @staticmethod
    def _extract_quality(params: list[str]) -> float:
        for param in params:
            if param.lower().startswith("q="):
                raw_value = param[2:].strip()
                try:
                    value = float(raw_value)
                except ValueError:
                    return 0.0
                return min(1.0, max(0.0, value))
        return 1.0

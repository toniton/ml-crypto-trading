from __future__ import annotations

from typing import ClassVar, Literal, Optional

from api.interfaces.timeframe import Timeframe


class AlpacaTimeframe:
    """Mapping between internal Timeframe enum values and Alpaca bar timeframes."""

    MAP: ClassVar[dict[Timeframe, str]] = {
        Timeframe.MIN1: "1Min",
        Timeframe.MIN5: "5Min",
        Timeframe.MIN15: "15Min",
        Timeframe.MIN30: "30Min",
        Timeframe.HOUR1: "1Hour",
        Timeframe.HOUR2: "2Hour",
        Timeframe.HOUR4: "4Hour",
        Timeframe.HOUR12: "12Hour",
        Timeframe.DAY1: "1Day",
        Timeframe.DAY7: "1Week",
        Timeframe.MON1: "1Month",
    }

    @classmethod
    def to_api_timeframe(cls, timeframe: Timeframe) -> str:
        """Convert Timeframe enum into Alpaca API timeframe string."""
        if timeframe not in cls.MAP:
            supported = ", ".join(tf.value for tf in cls.MAP)
            raise ValueError(
                f"Timeframe '{timeframe.value}' is not supported by Alpaca. "
                f"Supported timeframes: {supported}"
            )
        return cls.MAP[timeframe]


class AlpacaSymbol:
    """Symbol normalization helpers for Alpaca US equities and crypto pairs."""

    KNOWN_CRYPTO_BASES: ClassVar[frozenset[str]] = frozenset(
        {
            "BTC",
            "ETH",
            "SOL",
            "DOGE",
            "LTC",
            "BCH",
            "AVAX",
            "LINK",
            "UNI",
            "AAVE",
            "DOT",
            "MATIC",
            "SHIB",
            "XRP",
            "USDC",
            "USDT",
            "SUSHI",
            "MKR",
            "CRV",
            "GRT",
            "BAT",
            "YFI",
            "XTZ",
            "PEPE",
            "TRUMP",
            "SKY",
        }
    )
    CRYPTO_QUOTES: ClassVar[frozenset[str]] = frozenset({"USDT", "USDC", "BTC", "ETH"})
    KNOWN_QUOTES: ClassVar[tuple[str, ...]] = ("USDT", "USDC", "USD", "BTC", "ETH")

    @classmethod
    def split_canonical(cls, symbol: str) -> tuple[str, str]:
        """Split a symbol into uppercase (base, quote), defaulting quote to USD."""
        cleaned = symbol.strip().upper()
        for sep in ("_", "/", "-"):
            if sep in cleaned:
                parts = [part for part in cleaned.split(sep) if part]
                if len(parts) >= 2:
                    return parts[0], parts[1]
                if len(parts) == 1:
                    return parts[0], "USD"

        for quote in cls.KNOWN_QUOTES:
            if cleaned.endswith(quote) and len(cleaned) > len(quote):
                base = cleaned[: -len(quote)]
                if base in cls.KNOWN_CRYPTO_BASES or quote in cls.CRYPTO_QUOTES:
                    return base, quote

        return cleaned, "USD"

    @classmethod
    def to_canonical_symbol(cls, symbol: str) -> str:
        """Convert Alpaca equity or crypto symbol into canonical BASE_QUOTE format."""
        base, quote = cls.split_canonical(symbol)
        return f"{base}_{quote}"

    @classmethod
    def is_crypto_symbol(cls, symbol: str) -> bool:
        """Return True when a symbol matches Alpaca crypto pair heuristics."""
        cleaned = symbol.strip().upper()
        base, quote = cls.split_canonical(cleaned)
        if "/" in cleaned and quote in ("USD", *cls.CRYPTO_QUOTES):
            return True
        if base in cls.KNOWN_CRYPTO_BASES:
            return True
        if quote in cls.CRYPTO_QUOTES:
            return True
        return False

    @classmethod
    def to_api_symbol(
            cls,
            symbol: str,
            asset_class: Literal["us_equity", "crypto"],
    ) -> str:
        """Convert internal symbol into Alpaca API ticker format for asset class."""
        base, quote = cls.split_canonical(symbol)
        if asset_class == "crypto":
            return f"{base}/{quote}"
        return base

    @classmethod
    def position_symbol_to_base(
            cls,
            symbol: str,
            asset_class: Optional[str] = None,
    ) -> str:
        """Extract base currency/ticker symbol from an Alpaca position payload."""
        cleaned = symbol.strip().upper()
        if asset_class == "us_equity":
            return cleaned.split("/", maxsplit=1)[0].split("_", maxsplit=1)[0]
        if asset_class == "crypto":
            for sep in ("/", "_", "-"):
                if sep in cleaned:
                    return cleaned.split(sep, maxsplit=1)[0]
            for quote in cls.KNOWN_QUOTES:
                if cleaned.endswith(quote) and len(cleaned) > len(quote):
                    return cleaned[: -len(quote)]
            return cleaned
        base, _ = cls.split_canonical(cleaned)
        return base

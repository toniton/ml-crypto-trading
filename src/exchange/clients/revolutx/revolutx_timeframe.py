from __future__ import annotations

from typing import ClassVar

from api.interfaces.timeframe import Timeframe


class RevolutXTimeframe:
    """Mapping between internal Timeframe enum values and Revolut X minute intervals."""

    MAP: ClassVar[dict[Timeframe, int]] = {
        Timeframe.MIN1: 1,
        Timeframe.MIN5: 5,
        Timeframe.MIN15: 15,
        Timeframe.MIN30: 30,
        Timeframe.HOUR1: 60,
        Timeframe.HOUR4: 240,
        Timeframe.DAY1: 1440,
        Timeframe.DAY7: 10080,
    }

    @classmethod
    def to_interval(cls, timeframe: Timeframe) -> int:
        """Convert Timeframe enum into Revolut X candle interval in minutes."""
        if timeframe not in cls.MAP:
            supported = ", ".join(tf.value for tf in cls.MAP)
            raise ValueError(
                f"Timeframe '{timeframe.value}' is not supported by Revolut X. "
                f"Supported timeframes: {supported}"
            )
        return cls.MAP[timeframe]


class RevolutXSymbol:
    """Symbol format helpers for Revolut X (dash-separated) vs canonical underscores."""

    @staticmethod
    def to_api_symbol(symbol: str) -> str:
        """Convert internal/slash symbol (e.g. BTC_USD) into Revolut X format (BTC-USD)."""
        return symbol.strip().upper().replace("_", "-").replace("/", "-")

    @staticmethod
    def to_canonical_symbol(symbol: str) -> str:
        """Convert Revolut X symbol (BTC/USD or BTC-USD) into canonical BTC_USD."""
        return symbol.strip().upper().replace("/", "_").replace("-", "_")

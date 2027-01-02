from __future__ import annotations

import math
from typing import ClassVar

from api.interfaces.timeframe import Timeframe


class IBKRTimeframeMapper:
    """Maps MCT Timeframe values to Interactive Brokers historical bar settings."""

    _BAR_CONFIG: ClassVar[dict[Timeframe, tuple[str, int]]] = {
        Timeframe.MIN1: ("1 min", 60),
        Timeframe.MIN5: ("5 mins", 300),
        Timeframe.MIN15: ("15 mins", 900),
        Timeframe.MIN30: ("30 mins", 1800),
        Timeframe.HOUR1: ("1 hour", 3600),
        Timeframe.HOUR2: ("2 hours", 7200),
        Timeframe.HOUR4: ("4 hours", 14400),
        Timeframe.HOUR12: ("8 hours", 28800),
        Timeframe.DAY1: ("1 day", 86400),
        Timeframe.DAY7: ("1 W", 604800),
        Timeframe.MON1: ("1 M", 2592000),
    }

    _SECONDS_PER_DAY: ClassVar[int] = 86400
    _SECONDS_PER_WEEK: ClassVar[int] = 604800
    _SECONDS_PER_YEAR: ClassVar[int] = 365 * 86400
    _MAX_SECONDS_DURATION: ClassVar[int] = 86400

    @classmethod
    def to_bar_size_setting(cls, timeframe: Timeframe) -> str:
        """Return the IBKR barSizeSetting string for the given Timeframe."""
        entry = cls._BAR_CONFIG.get(timeframe)
        if entry is None:
            raise ValueError(f"Unsupported IBKR timeframe: {timeframe}")
        return entry[0]

    @classmethod
    def bar_seconds(cls, timeframe: Timeframe) -> int:
        """Return the bar duration in seconds for the given Timeframe."""
        entry = cls._BAR_CONFIG.get(timeframe)
        if entry is None:
            raise ValueError(f"Unsupported IBKR timeframe: {timeframe}")
        return entry[1]

    @classmethod
    def build_duration_str(
            cls,
            span_seconds: float,
            timeframe: Timeframe,
            limit: int | None = None,
    ) -> str:
        """Return an IBKR-compliant durationStr covering span_seconds or limit bars."""
        bar_secs = cls.bar_seconds(timeframe)
        effective_span = float(span_seconds)
        if limit is not None and limit > 0:
            effective_span = max(effective_span, float(limit) * bar_secs)
        effective_span = max(effective_span, float(bar_secs))

        if effective_span <= cls._MAX_SECONDS_DURATION and timeframe in (
            Timeframe.MIN1,
            Timeframe.MIN5,
            Timeframe.MIN15,
            Timeframe.MIN30,
        ):
            return f"{max(60, int(math.ceil(effective_span)))} S"

        days = max(1, int(math.ceil(effective_span / cls._SECONDS_PER_DAY)))
        if days <= 365:
            return f"{days} D"
        years = max(1, int(math.ceil(effective_span / cls._SECONDS_PER_YEAR)))
        return f"{years} Y"

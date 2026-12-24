from __future__ import annotations

from typing import Sequence

import numpy as np

from api.interfaces.trade import Trade


class ReturnFrequencyEstimator:
    """Infers annualization periods_per_year from timestamps or trade histories."""

    SECONDS_PER_YEAR = 365.25 * 86_400.0
    EPOCH_MS_THRESHOLD = 100_000_000_000.0
    DEFAULT_PERIODS_PER_YEAR = 252.0
    MIN_PERIODS_PER_YEAR = 1.0
    MAX_PERIODS_PER_YEAR = 525_960.0

    @classmethod
    def normalize_timestamp(cls, timestamp: int | float) -> float:
        """Convert epoch milliseconds or seconds to epoch seconds."""
        value = float(timestamp)
        if value >= cls.EPOCH_MS_THRESHOLD:
            return value / 1000.0
        return value

    @classmethod
    def clamp_periods_per_year(cls, value: float) -> float:
        """Clamp an annualization factor to a safe finite range."""
        return max(cls.MIN_PERIODS_PER_YEAR, min(cls.MAX_PERIODS_PER_YEAR, float(value)))

    @classmethod
    def estimate_from_timestamps(
        cls,
        timestamps: Sequence[int | float],
        default: float = DEFAULT_PERIODS_PER_YEAR,
    ) -> float:
        """Estimate periods per year from the median positive inter-bar delta."""
        if len(timestamps) < 2:
            return float(default)
        normalized = sorted(
            cls.normalize_timestamp(ts)
            for ts in timestamps
            if np.isfinite(float(ts))
        )
        if len(normalized) < 2:
            return float(default)
        arr = np.asarray(normalized, dtype=np.float64)
        deltas = np.diff(arr)
        positive_deltas = deltas[deltas > 0.0]
        if positive_deltas.size == 0:
            return float(default)
        median_delta = float(np.median(positive_deltas))
        if median_delta <= 0.0 or not np.isfinite(median_delta):
            return float(default)
        return cls.clamp_periods_per_year(cls.SECONDS_PER_YEAR / median_delta)

    @classmethod
    def estimate_from_trades(
        cls,
        trades: Sequence[Trade],
        default: float = DEFAULT_PERIODS_PER_YEAR,
    ) -> float:
        """Estimate annualized trade frequency from closed trade timestamps."""
        if len(trades) < 2:
            return float(default)
        timestamps = sorted(
            cls.normalize_timestamp(
                trade.exit_timestamp if trade.exit_timestamp else trade.entry_timestamp
            )
            for trade in trades
        )
        span_seconds = timestamps[-1] - timestamps[0]
        if span_seconds <= 0.0 or not np.isfinite(span_seconds):
            return float(default)
        rate = ((len(trades) - 1) * cls.SECONDS_PER_YEAR) / span_seconds
        return cls.clamp_periods_per_year(rate)

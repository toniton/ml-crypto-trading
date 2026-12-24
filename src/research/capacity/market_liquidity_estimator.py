from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

import numpy as np

from api.interfaces.market_data import MarketData


@dataclass(frozen=True)
class MarketLiquidityEstimate:
    """Observed or fallback bar notional volume and realized volatility."""

    avg_bar_notional_volume: float
    avg_volatility: float
    bar_count: int
    used_volume_fallback: bool
    used_volatility_fallback: bool

    def to_note(self) -> str:
        """Build a concise human-readable provenance note for capacity reports."""
        if self.used_volume_fallback and self.used_volatility_fallback:
            return (
                f"Liquidity and volatility used fallback defaults "
                f"(${self.avg_bar_notional_volume:,.0f}/bar, "
                f"vol={self.avg_volatility:.4f}) because market series data "
                f"was unavailable."
            )
        vol_src = (
            "fallback default"
            if self.used_volume_fallback
            else f"median of {self.bar_count} market bars"
        )
        sigma_src = (
            "fallback default"
            if self.used_volatility_fallback
            else f"realized std across {self.bar_count} bars"
        )
        return (
            f"Derived bar liquidity ${self.avg_bar_notional_volume:,.0f}/bar "
            f"({vol_src}) and bar volatility {self.avg_volatility:.4f} ({sigma_src})."
        )


class MarketLiquidityEstimator:
    """Estimates typical bar notional volume and volatility from market_series."""

    DEFAULT_BAR_NOTIONAL_VOLUME = 500_000.0
    DEFAULT_VOLATILITY = 0.015
    MIN_VOLATILITY = 1e-4
    MAX_VOLATILITY = 0.50

    @classmethod
    def estimate(
        cls,
        market_series: Sequence[MarketData],
        default_volume: float = DEFAULT_BAR_NOTIONAL_VOLUME,
        default_volatility: float = DEFAULT_VOLATILITY,
    ) -> MarketLiquidityEstimate:
        """Compute robust median notional volume and realized close-to-close volatility."""
        if not market_series:
            return MarketLiquidityEstimate(
                avg_bar_notional_volume=float(default_volume),
                avg_volatility=float(default_volatility),
                bar_count=0,
                used_volume_fallback=True,
                used_volatility_fallback=True,
            )

        notionals: list[float] = []
        closes: list[float] = []
        for bar in market_series:
            close_price = float(bar.close_price)
            volume = float(bar.volume)
            if np.isfinite(close_price) and close_price > 0.0:
                closes.append(close_price)
                if np.isfinite(volume) and volume > 0.0:
                    notionals.append(close_price * volume)

        if notionals:
            est_volume = float(np.median(np.asarray(notionals, dtype=np.float64)))
            used_vol_fallback = False
        else:
            est_volume = float(default_volume)
            used_vol_fallback = True

        est_volatility = float(default_volatility)
        used_sigma_fallback = True
        if len(closes) >= 3:
            close_arr = np.asarray(closes, dtype=np.float64)
            prev_closes = close_arr[:-1]
            curr_closes = close_arr[1:]
            rets = (curr_closes - prev_closes) / prev_closes
            rets = rets[np.isfinite(rets)]
            if rets.size >= 2:
                sigma = float(np.std(rets, ddof=1))
                if np.isfinite(sigma) and sigma > 1e-9:
                    est_volatility = max(
                        cls.MIN_VOLATILITY,
                        min(cls.MAX_VOLATILITY, sigma),
                    )
                    used_sigma_fallback = False

        return MarketLiquidityEstimate(
            avg_bar_notional_volume=round(est_volume, 2),
            avg_volatility=round(est_volatility, 6),
            bar_count=len(market_series),
            used_volume_fallback=used_vol_fallback,
            used_volatility_fallback=used_sigma_fallback,
        )

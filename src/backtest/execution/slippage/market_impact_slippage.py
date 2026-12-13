from __future__ import annotations

import math
from decimal import Decimal

from api.interfaces.asset import Asset
from api.interfaces.trade_action import TradeAction


class MarketImpactSlippageModel:
    """Volume- and volatility-aware slippage model using half-spread + square-root market impact."""

    def __init__(
        self,
        half_spread_bps: float = 2.0,
        impact_coefficient: float = 0.5,
        default_volatility: float = 0.015,
        max_participation_rate: float = 0.05,
    ) -> None:
        self._half_spread_bps = max(0.0, float(half_spread_bps))
        self._impact_coefficient = max(0.0, float(impact_coefficient))
        self._default_volatility = max(1e-6, float(default_volatility))
        self._max_participation_rate = max(1e-4, min(1.0, float(max_participation_rate)))

    @property
    def max_participation_rate(self) -> float:
        return self._max_participation_rate

    def apply(self, trade_action: TradeAction, price: Decimal, asset: Asset) -> Decimal:
        """Apply baseline half-spread slippage conforming to the SlippageModel protocol."""
        _ = asset
        slip_frac = Decimal(str(self._half_spread_bps / 10_000.0))
        if trade_action == TradeAction.BUY:
            return price * (Decimal("1") + slip_frac)
        return max(Decimal("0"), price * (Decimal("1") - slip_frac))

    def estimate_impact_bps(
        self,
        order_notional: float,
        bar_notional_volume: float,
        volatility: float | None = None,
    ) -> tuple[float, float]:
        """Return (total_slippage_bps, fillable_fraction) for an order against bar liquidity."""
        if order_notional <= 0.0:
            return self._half_spread_bps, 1.0
        if bar_notional_volume <= 0.0:
            return self._half_spread_bps + 100.0, 0.0

        participation = order_notional / bar_notional_volume
        fillable_fraction = min(1.0, self._max_participation_rate / participation) if participation > 0 else 1.0
        effective_participation = min(participation, self._max_participation_rate)
        vol = self._default_volatility if volatility is None or volatility <= 0 else float(volatility)
        impact_frac = self._impact_coefficient * vol * math.sqrt(effective_participation)
        total_bps = self._half_spread_bps + (impact_frac * 10_000.0)
        return round(total_bps, 4), round(fillable_fraction, 4)

    def apply_with_impact(
        self,
        trade_action: TradeAction,
        price: Decimal,
        order_notional: float,
        bar_notional_volume: float,
        volatility: float | None = None,
    ) -> tuple[Decimal, float, float]:
        """Return (execution_price, slippage_bps, fillable_fraction)."""
        bps, fillable = self.estimate_impact_bps(order_notional, bar_notional_volume, volatility)
        slip_frac = Decimal(str(bps / 10_000.0))
        if trade_action == TradeAction.BUY:
            exec_price = price * (Decimal("1") + slip_frac)
        else:
            exec_price = max(Decimal("0"), price * (Decimal("1") - slip_frac))
        return exec_price, bps, fillable

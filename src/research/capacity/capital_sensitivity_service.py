from __future__ import annotations

import math
from typing import Optional, Sequence

import numpy as np

from api.interfaces.research import CapitalCapacityReport, CapitalTierMetrics
from api.interfaces.trade import Trade
from src.backtest.execution.slippage.market_impact_slippage import (
    MarketImpactSlippageModel,
)


class CapitalSensitivityService:
    """Simulates strategy return, Sharpe, and slippage decay across initial capital tiers."""

    DEFAULT_CAPITAL_TIERS = (5_000.0, 10_000.0, 25_000.0, 50_000.0, 100_000.0, 200_000.0)
    DEFAULT_BAR_NOTIONAL_VOLUME = 500_000.0

    def __init__(
        self,
        impact_model: Optional[MarketImpactSlippageModel] = None,
        periods_per_year: float = 365.0,
        target_sharpe_floor: float = 0.5,
    ) -> None:
        self._impact_model = impact_model or MarketImpactSlippageModel()
        self._periods_per_year = float(periods_per_year)
        self._target_sharpe_floor = float(target_sharpe_floor)

    def evaluate(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        ticker_symbol: str,
        trades: Sequence[Trade],
        base_initial_balance: float = 10_000.0,
        avg_bar_notional_volume: float = DEFAULT_BAR_NOTIONAL_VOLUME,
        avg_volatility: float = 0.015,
        capital_tiers: Sequence[float] = DEFAULT_CAPITAL_TIERS,
        periods_per_year: Optional[float] = None,
        liquidity_source_note: Optional[str] = None,
    ) -> CapitalCapacityReport:
        """Estimate capacity-adjusted performance across capital sizes."""
        if not trades:
            return CapitalCapacityReport(
                ticker_symbol=ticker_symbol,
                target_sharpe_floor=self._target_sharpe_floor,
                notes=["No trades available for capital capacity estimation."],
            )

        base_cap = max(1.0, float(base_initial_balance))
        bar_vol = max(1.0, float(avg_bar_notional_volume))
        effective_ppy = (
            float(periods_per_year)
            if periods_per_year is not None and periods_per_year > 0.0
            else self._periods_per_year
        )
        ann = math.sqrt(effective_ppy)

        tiers: list[CapitalTierMetrics] = []
        max_practical: Optional[float] = None
        limiting_factor: Optional[str] = None

        for capital in sorted(float(c) for c in capital_tiers if float(c) > 0):
            scale = capital / base_cap
            tier_returns: list[float] = []
            slippages_bps: list[float] = []
            fill_rates: list[float] = []
            utilizations: list[float] = []
            equity = capital
            peak = capital
            max_dd = 0.0

            for trade in trades:
                base_notional = float(trade.entry_price) * float(trade.quantity)
                target_notional = base_notional * scale
                bps, fillable = self._impact_model.estimate_impact_bps(
                    order_notional=target_notional,
                    bar_notional_volume=bar_vol,
                    volatility=avg_volatility,
                )
                executed_notional = target_notional * fillable
                slippages_bps.append(bps)
                fill_rates.append(fillable * 100.0)
                utilizations.append(min(100.0, (executed_notional / max(1.0, equity)) * 100.0))

                gross_return_on_notional = (
                    float(trade.gross_pnl) / base_notional if base_notional > 1e-9 else 0.0
                )
                fee_rate = float(trade.fees) / (2.0 * base_notional) if base_notional > 1e-9 else 0.001
                round_trip_impact_frac = (2.0 * bps) / 10_000.0
                trade_net_pnl = executed_notional * (
                    gross_return_on_notional - (2.0 * fee_rate) - round_trip_impact_frac
                )

                prev_eq = equity
                equity = max(1e-6, equity + trade_net_pnl)
                peak = max(peak, equity)
                dd = ((peak - equity) / peak) * 100.0 if peak > 0 else 0.0
                max_dd = max(max_dd, dd)
                tier_returns.append(trade_net_pnl / prev_eq if prev_eq > 1e-6 else 0.0)

            ret_arr = np.asarray(tier_returns, dtype=np.float64)
            std = float(np.std(ret_arr, ddof=1)) if ret_arr.size > 1 else 0.0
            sharpe = (float(np.mean(ret_arr)) / std) * ann if std > 1e-12 else 0.0
            net_ret_pct = ((equity - capital) / capital) * 100.0
            avg_bps = float(np.mean(slippages_bps)) if slippages_bps else 0.0
            avg_fill = float(np.mean(fill_rates)) if fill_rates else 100.0
            avg_util = float(np.mean(utilizations)) if utilizations else 0.0

            tiers.append(
                CapitalTierMetrics(
                    initial_capital=capital,
                    net_return_pct=round(net_ret_pct, 4),
                    capacity_adjusted_sharpe=round(sharpe, 4),
                    avg_slippage_bps=round(avg_bps, 2),
                    fill_rate_pct=round(avg_fill, 2),
                    capital_utilization_pct=round(avg_util, 2),
                    max_drawdown_pct=round(max_dd, 4),
                )
            )

            if sharpe >= self._target_sharpe_floor and net_ret_pct > 0.0 and avg_fill >= 50.0:
                max_practical = capital
            elif limiting_factor is None:
                if avg_fill < 50.0:
                    limiting_factor = "Order-book liquidity / bar volume participation cap"
                elif avg_bps > 25.0:
                    limiting_factor = "Market-impact slippage erosion"
                else:
                    limiting_factor = "Risk-adjusted return below Sharpe floor"

        notes = [
            f"Modeled against average bar notional volume ${bar_vol:,.0f} "
            f"(max {self._impact_model.max_participation_rate * 100:.1f}% participation per fill)."
        ]
        if liquidity_source_note:
            notes.append(liquidity_source_note)
        if max_practical is None:
            notes.append("Strategy did not meet target Sharpe floor at any tested capital tier.")

        return CapitalCapacityReport(
            ticker_symbol=ticker_symbol,
            max_practical_capital=max_practical,
            target_sharpe_floor=self._target_sharpe_floor,
            tiers=tiers,
            limiting_factor=limiting_factor,
            notes=notes,
        )

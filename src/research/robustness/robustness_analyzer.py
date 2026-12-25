from __future__ import annotations

import math
from typing import Optional, Sequence

import numpy as np

from api.interfaces.research import CostStressPoint, RobustnessReport
from api.interfaces.trade import Trade
from src.trading.analytics.trade_attribution_service import TradeAttributionService


class RobustnessAnalyzer:
    """Evaluates transaction-cost sensitivity and regime concentration on trade histories."""

    DEFAULT_COST_MULTIPLIERS = (1.0, 1.5, 2.0, 3.0)
    REGIME_CONCENTRATION_WARNING_PCT = 80.0

    def __init__(self, periods_per_year: float = 365.0) -> None:
        self._periods_per_year = float(periods_per_year)

    def analyze(
        self,
        trades: Sequence[Trade],
        initial_balance: float = 10_000.0,
        cost_multipliers: Sequence[float] = DEFAULT_COST_MULTIPLIERS,
        periods_per_year: Optional[float] = None,
    ) -> RobustnessReport:
        """Compute cost-stress curve, break-even cost multiplier, and regime concentration."""
        if not trades:
            return RobustnessReport(notes=["No completed trades available for robustness analysis."])

        balance = max(1.0, float(initial_balance))
        gross_pnls = np.array([float(t.gross_pnl) for t in trades], dtype=np.float64)
        base_costs = np.array(
            [abs(float(t.fees)) + abs(float(t.slippage)) for t in trades],
            dtype=np.float64,
        )
        base_fees = np.array([float(t.fees) for t in trades], dtype=np.float64)

        stress_points: list[CostStressPoint] = []
        effective_ppy = (
            float(periods_per_year)
            if periods_per_year is not None and periods_per_year > 0.0
            else self._periods_per_year
        )
        ann = math.sqrt(effective_ppy)
        for mult in cost_multipliers:
            scaled_net = gross_pnls - (base_costs * float(mult))
            equity = balance + np.cumsum(scaled_net)
            prev_equity = np.concatenate(([balance], equity[:-1]))
            returns = np.where(prev_equity > 1e-9, scaled_net / prev_equity, 0.0)
            std = float(np.std(returns, ddof=1)) if returns.size > 1 else 0.0
            sharpe = (float(np.mean(returns)) / std) * ann if std > 1e-12 else 0.0
            peaks = np.maximum.accumulate(np.concatenate(([balance], equity)))
            eq_with_start = np.concatenate(([balance], equity))
            max_dd = float(np.max((peaks - eq_with_start) / np.where(peaks > 0, peaks, 1.0)) * 100.0)
            net_ret_pct = ((float(equity[-1]) - balance) / balance) * 100.0
            stress_points.append(
                CostStressPoint(
                    cost_multiplier=round(float(mult), 2),
                    net_return_pct=round(net_ret_pct, 4),
                    sharpe_ratio=round(sharpe, 4),
                    max_drawdown_pct=round(max_dd, 4),
                    total_fees=round(float(np.sum(base_fees) * float(mult)), 4),
                )
            )

        total_gross = float(np.sum(gross_pnls))
        total_base_cost = float(np.sum(base_costs))
        break_even: Optional[float] = None
        if total_base_cost > 1e-9 and total_gross > 0.0:
            break_even = round(total_gross / total_base_cost, 2)

        regime_conc, dominant_regime = self._compute_regime_concentration(list(trades))
        notes: list[str] = []
        if break_even is not None and break_even < 1.5:
            notes.append(
                f"Low cost margin: strategy breaks even at {break_even:.2f}x current fees/slippage."
            )
        if regime_conc is not None and regime_conc >= self.REGIME_CONCENTRATION_WARNING_PCT:
            notes.append(
                f"High regime concentration: {regime_conc:.1f}% of positive PnL came from {dominant_regime}."
            )

        return RobustnessReport(
            cost_stress=stress_points,
            break_even_cost_multiplier=break_even,
            regime_concentration_pct=regime_conc,
            dominant_regime=dominant_regime,
            notes=notes,
        )

    @staticmethod
    def _compute_regime_concentration(trades: list[Trade]) -> tuple[Optional[float], Optional[str]]:
        by_regime = TradeAttributionService.attribute_by_regime(trades)
        positive_pnls = {
            regime: float(metrics.net_pnl)
            for regime, metrics in by_regime.items()
            if float(metrics.net_pnl) > 0.0
        }
        if not positive_pnls:
            return None, None
        total_pos = sum(positive_pnls.values())
        dominant = max(positive_pnls, key=lambda r: positive_pnls[r])
        return round((positive_pnls[dominant] / total_pos) * 100.0, 2), dominant

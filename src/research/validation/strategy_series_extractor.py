from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Optional

import numpy as np

from api.interfaces.market_data import MarketData
from src.backtest.domain.result import BacktestResult, PortfolioSnapshot
from src.research.validation.return_frequency_estimator import ReturnFrequencyEstimator


@dataclass(frozen=True)
class ExtractedStrategySeries:
    """Timestamp-indexed strategy returns with optional aligned market exposure series."""

    timestamps: list[float]
    strategy_returns: list[float]
    market_returns: Optional[list[float]]
    positions: Optional[list[float]]
    source: Literal["snapshots", "trades"]


class StrategySeriesExtractor:
    """Extracts aligned return, market-return, and exposure series from BacktestResult."""

    MIN_SNAPSHOTS = 6
    MAX_ABS_EXPOSURE = 5.0

    @classmethod
    def extract(cls, result: BacktestResult) -> ExtractedStrategySeries:
        """Build return series and, when market bars align, market_returns and positions."""
        snapshots = result.portfolio_snapshots
        if snapshots and len(snapshots) >= cls.MIN_SNAPSHOTS:
            return cls._extract_from_snapshots(
                ticker_symbol=result.ticker_symbol,
                snapshots=snapshots,
                market_series=result.market_series,
            )

        trade_timestamps = [
            ReturnFrequencyEstimator.normalize_timestamp(
                trade.exit_timestamp if trade.exit_timestamp else trade.entry_timestamp
            )
            for trade in result.trades
        ]
        trade_returns = [float(trade.return_pct) / 100.0 for trade in result.trades]
        return ExtractedStrategySeries(
            timestamps=trade_timestamps,
            strategy_returns=trade_returns,
            market_returns=None,
            positions=None,
            source="trades",
        )

    @classmethod
    def _extract_from_snapshots(
        cls,
        ticker_symbol: str,
        snapshots: list[PortfolioSnapshot],
        market_series: list[MarketData],
    ) -> ExtractedStrategySeries:
        ordered = sorted(
            snapshots,
            key=lambda snap: ReturnFrequencyEstimator.normalize_timestamp(snap.timestamp),
        )
        snap_ts = [
            ReturnFrequencyEstimator.normalize_timestamp(snap.timestamp)
            for snap in ordered
        ]
        equities = np.asarray([float(snap.equity) for snap in ordered], dtype=np.float64)
        prev_eq = equities[:-1]
        curr_eq = equities[1:]
        valid_eq = prev_eq > 1e-9
        strat_rets = np.where(
            valid_eq, (curr_eq - prev_eq) / np.where(valid_eq, prev_eq, 1.0), 0.0
        )

        market_rets, positions = cls._align_market_exposure(
            ticker_symbol=ticker_symbol,
            snapshots=ordered,
            snap_ts=snap_ts,
            equities=equities,
            market_series=market_series,
        )
        return ExtractedStrategySeries(
            timestamps=snap_ts[1:],
            strategy_returns=[float(val) for val in strat_rets],
            market_returns=market_rets,
            positions=positions,
            source="snapshots",
        )

    @classmethod
    def _align_market_exposure(
        cls,
        ticker_symbol: str,
        snapshots: list[PortfolioSnapshot],
        snap_ts: list[float],
        equities: np.ndarray,
        market_series: list[MarketData],
    ) -> tuple[Optional[list[float]], Optional[list[float]]]:
        if not market_series:
            return None, None

        close_by_ts: dict[float, float] = {}
        for market_bar in market_series:
            ts = ReturnFrequencyEstimator.normalize_timestamp(market_bar.timestamp)
            close_price = float(market_bar.close_price)
            if np.isfinite(ts) and np.isfinite(close_price) and close_price > 0.0:
                close_by_ts[ts] = close_price

        if len(close_by_ts) < cls.MIN_SNAPSHOTS:
            return None, None

        aligned_closes: list[float] = []
        for ts in snap_ts:
            close_price = close_by_ts.get(ts)
            if close_price is None:
                return None, None
            aligned_closes.append(close_price)

        market_rets: list[float] = []
        positions: list[float] = []
        for idx in range(1, len(snapshots)):
            prev_close = aligned_closes[idx - 1]
            curr_close = aligned_closes[idx]
            mkt_ret = (curr_close - prev_close) / prev_close
            prev_eq = float(equities[idx - 1])
            qty = cls._resolve_position_qty(snapshots[idx - 1], ticker_symbol)
            exposure = (qty * prev_close) / prev_eq if prev_eq > 1e-9 else 0.0
            clipped = max(-cls.MAX_ABS_EXPOSURE, min(cls.MAX_ABS_EXPOSURE, exposure))
            if not np.isfinite(mkt_ret) or not np.isfinite(clipped):
                return None, None
            market_rets.append(float(mkt_ret))
            positions.append(float(clipped))

        if len(market_rets) != len(snapshots) - 1:
            return None, None
        return market_rets, positions

    @staticmethod
    def _normalize_symbol(symbol: str) -> str:
        return symbol.strip().replace("/", "_").replace("-", "_").upper()

    @classmethod
    def _resolve_position_qty(
        cls,
        snapshot: PortfolioSnapshot,
        ticker_symbol: str,
    ) -> float:
        if not snapshot.positions:
            return 0.0
        target = cls._normalize_symbol(ticker_symbol)
        for key, qty in snapshot.positions.items():
            if cls._normalize_symbol(key) == target:
                return float(qty)
        if len(snapshot.positions) == 1:
            only_qty = next(iter(snapshot.positions.values()))
            return float(only_qty)
        return 0.0

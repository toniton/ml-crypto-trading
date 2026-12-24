from __future__ import annotations

from contextlib import contextmanager
from decimal import Decimal
import math
from unittest.mock import MagicMock

import pytest

from api.interfaces.backtest_request import ExecutionConfiguration
from api.interfaces.market_data import MarketData
from api.interfaces.trade import Trade
from src.backtest.domain.result import BacktestResult, PortfolioSnapshot
from src.core.interfaces.database_manager import DatabaseManager
from src.database.repositories.providers.postgres_backtest_repository import (
    PostgresBacktestRepository,
)
from src.database.repositories.providers.postgres_experiment_repository import (
    PostgresExperimentRepository,
)
from src.database.repositories.providers.postgres_trade_repository import (
    PostgresTradeRepository,
)
from src.research.validation.strategy_series_extractor import StrategySeriesExtractor
from src.server.services.research_report_service import ResearchReportService


def _mock_db(bt_result: BacktestResult) -> MagicMock:
    bt_repo = MagicMock()
    bt_repo.get_result.return_value = bt_result
    exp_repo = MagicMock()
    exp_repo.list_experiments.return_value = [
        {
            "ticker_symbol": bt_result.ticker_symbol,
            "status": "COMPLETED",
            "base_commit_hash": "abc12345",
            "run_bindings": [{"backtest_session_id": bt_result.session_id}],
        }
    ]
    trade_repo = MagicMock()
    trade_repo.get_recent_by_ticker_symbol.return_value = []
    repos = {
        PostgresBacktestRepository: bt_repo,
        PostgresExperimentRepository: exp_repo,
        PostgresTradeRepository: trade_repo,
    }
    uow = MagicMock()
    uow.get_repository.side_effect = repos.get

    @contextmanager
    def _uow_ctx():
        yield uow

    db_manager = MagicMock(spec=DatabaseManager)
    db_manager.get_unit_of_work.side_effect = _uow_ctx
    return db_manager


def _build_oscillating_result(
    count: int = 80,
    always_long: bool = False,
    symbol_key: str = "BTC/USD",
    market_ts_ms: bool = False,
) -> BacktestResult:
    base_ts = 1_700_000_000
    price = 100.0
    equity = 10_000.0
    market_bars: list[MarketData] = []
    snapshots: list[PortfolioSnapshot] = []

    for i in range(count):
        ts = base_ts + i * 3600
        market_ts = float(ts * 1000) if market_ts_ms else float(ts)
        # Predictable oscillating return to test signal timing vs circular shift
        next_ret = 0.01 * math.sin(i * 0.5)
        exposure = 1.0 if always_long else (1.0 if next_ret > 0.0 else 0.0)
        qty = (equity * exposure) / price
        snapshots.append(
            PortfolioSnapshot(
                timestamp=ts,
                cash=Decimal(f"{equity * (1.0 - exposure):.4f}"),
                positions={symbol_key: Decimal(f"{qty:.6f}")} if qty > 0 else {},
                equity=Decimal(f"{equity:.4f}"),
            )
        )
        market_bars.append(
            MarketData(
                volume=Decimal("1000"),
                high_price=Decimal(f"{price * 1.005:.4f}"),
                low_price=Decimal(f"{price * 0.995:.4f}"),
                close_price=Decimal(f"{price:.4f}"),
                timestamp=market_ts,
            )
        )
        price *= 1.0 + next_ret
        equity *= 1.0 + exposure * next_ret

    return BacktestResult(
        session_id="sess_osc",
        ticker_symbol="BTC_USD",
        initial_balance=Decimal("10000"),
        final_balance=Decimal(f"{equity:.4f}"),
        final_equity=Decimal(f"{equity:.4f}"),
        execution=ExecutionConfiguration(),
        portfolio_snapshots=snapshots,
        market_series=market_bars,
    )


class TestCircularShiftPlaceboIntegration:
    def test_extractor_aligns_ms_timestamps_and_normalized_symbol_keys(self) -> None:
        result = _build_oscillating_result(count=40, symbol_key="BTC/USD", market_ts_ms=True)
        extracted = StrategySeriesExtractor.extract(result)

        assert extracted.source == "snapshots"
        assert extracted.market_returns is not None
        assert extracted.positions is not None
        assert len(extracted.market_returns) == len(extracted.strategy_returns)
        assert len(extracted.positions) == len(extracted.strategy_returns)
        assert any(pos > 0.5 for pos in extracted.positions)

    def test_timing_strategy_beats_circular_shift_while_always_long_does_not(self) -> None:
        timed = _build_oscillating_result(count=80, always_long=False)
        always_long = _build_oscillating_result(count=80, always_long=True)

        timed_report = ResearchReportService(db_manager=_mock_db(timed)).build_report("BTC_USD")
        long_report = ResearchReportService(db_manager=_mock_db(always_long)).build_report(
            "BTC_USD"
        )

        timed_placebo = timed_report.statistical_validation.placebo
        long_placebo = long_report.statistical_validation.placebo
        assert "circular signal-shift" in timed_placebo.note
        assert "circular signal-shift" in long_placebo.note
        assert timed_placebo.empirical_p_value is not None
        assert timed_placebo.empirical_p_value < 0.05
        assert long_placebo.empirical_p_value is not None
        assert long_placebo.empirical_p_value > 0.05

    def test_trade_only_result_falls_back_to_block_sign_flip(self) -> None:
        trades = [
            Trade.create(
                ticker_symbol="BTC_USD",
                entry_order_uuid=f"e_{i}",
                exit_order_uuid=f"x_{i}",
                entry_price=Decimal("100"),
                exit_price=Decimal("102"),
                quantity=Decimal("1"),
                entry_fee=Decimal("0"),
                exit_fee=Decimal("0"),
                entry_timestamp=1_700_000_000.0 + i * 3600.0,
                exit_timestamp=1_700_000_000.0 + i * 3600.0 + 1800.0,
            )
            for i in range(12)
        ]
        legacy = BacktestResult(
            session_id="sess_legacy",
            ticker_symbol="BTC_USD",
            initial_balance=Decimal("10000"),
            final_balance=Decimal("10024"),
            final_equity=Decimal("10024"),
            execution=ExecutionConfiguration(),
            trades=trades,
        )

        report = ResearchReportService(db_manager=_mock_db(legacy)).build_report("BTC_USD")
        assert "block sign-flip" in report.statistical_validation.placebo.note

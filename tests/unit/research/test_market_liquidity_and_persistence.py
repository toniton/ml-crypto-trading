from __future__ import annotations

from contextlib import contextmanager
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from api.interfaces.backtest_request import ExecutionConfiguration
from api.interfaces.market_data import MarketData
from api.interfaces.trade import Trade
from src.backtest.domain.result import BacktestResult, PortfolioSnapshot
from src.core.interfaces.database_manager import DatabaseManager
from src.database.dao.backtest_result_dao import BacktestResultDao
from src.database.repositories.mappers.backtest_db_vs_entity_mapper import (
    BacktestDBVSEntityMapper,
)
from src.database.repositories.providers.postgres_backtest_repository import (
    PostgresBacktestRepository,
)
from src.database.repositories.providers.postgres_experiment_repository import (
    PostgresExperimentRepository,
)
from src.database.repositories.providers.postgres_trade_repository import (
    PostgresTradeRepository,
)
from src.research.capacity.market_liquidity_estimator import MarketLiquidityEstimator
from src.server.services.research_report_service import ResearchReportService


def _make_market_bars(
    count: int,
    base_price: float,
    volume: float,
    step_pct: float = 0.005,
) -> list[MarketData]:
    bars: list[MarketData] = []
    price = base_price
    for i in range(count):
        price *= 1.0 + (step_pct if i % 2 == 0 else -step_pct * 0.8)
        bars.append(
            MarketData(
                volume=Decimal(f"{volume:.4f}"),
                high_price=Decimal(f"{price * 1.002:.4f}"),
                low_price=Decimal(f"{price * 0.998:.4f}"),
                close_price=Decimal(f"{price:.4f}"),
                timestamp=1_700_000_000.0 + i * 3600.0,
            )
        )
    return bars


def _make_trades(ticker: str, count: int = 12) -> list[Trade]:
    base = 1_700_000_000.0
    return [
        Trade.create(
            ticker_symbol=ticker,
            entry_order_uuid=f"e_{i}",
            exit_order_uuid=f"x_{i}",
            entry_price=Decimal("1000"),
            exit_price=Decimal("1015" if i % 3 != 0 else "995"),
            quantity=Decimal("2"),
            entry_fee=Decimal("1"),
            exit_fee=Decimal("1"),
            entry_timestamp=base + i * 3600.0,
            exit_timestamp=base + i * 3600.0 + 1800.0,
        )
        for i in range(count)
    ]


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


class TestBacktestPersistenceAndMarketLiquidity:
    def test_mapper_round_trips_snapshots_and_market_series(self) -> None:
        bars = _make_market_bars(10, base_price=50_000.0, volume=10.0)
        snapshots = [
            PortfolioSnapshot(
                timestamp=int(bar.timestamp),
                cash=Decimal("9000"),
                positions={"BTC_USD": Decimal("0.02")},
                equity=Decimal("10000"),
            )
            for bar in bars
        ]
        result = BacktestResult(
            session_id="sess_rt",
            ticker_symbol="BTC_USD",
            initial_balance=Decimal("10000"),
            final_balance=Decimal("9000"),
            final_equity=Decimal("10000"),
            execution=ExecutionConfiguration(),
            portfolio_snapshots=snapshots,
            market_series=bars,
            trades=_make_trades("BTC_USD", count=2),
        )

        dao = BacktestDBVSEntityMapper.result_to_dao(result)
        loaded = BacktestDBVSEntityMapper.dao_to_result(dao)

        assert len(loaded.portfolio_snapshots) == 10
        assert loaded.portfolio_snapshots[0].positions["BTC_USD"] == Decimal("0.02")
        assert len(loaded.market_series) == 10
        assert loaded.market_series[0].close_price == bars[0].close_price

    def test_mapper_downsamples_large_series_and_handles_legacy_rows(self) -> None:
        large_bars = _make_market_bars(2500, base_price=100.0, volume=500.0)
        result = BacktestResult(
            session_id="sess_big",
            ticker_symbol="SOL_USD",
            initial_balance=Decimal("10000"),
            final_balance=Decimal("10000"),
            final_equity=Decimal("10000"),
            execution=ExecutionConfiguration(),
            market_series=large_bars,
        )

        dao = BacktestDBVSEntityMapper.result_to_dao(result)
        loaded = BacktestDBVSEntityMapper.dao_to_result(dao)
        assert len(loaded.market_series) == BacktestDBVSEntityMapper.MAX_PERSISTED_SERIES_POINTS
        assert loaded.market_series[0].timestamp == large_bars[0].timestamp
        assert loaded.market_series[-1].timestamp == large_bars[-1].timestamp

        legacy_dao = BacktestResultDao(
            session_id="sess_legacy",
            ticker_symbol="BTC_USD",
            data={
                "initial_balance": "10000",
                "final_balance": "10000",
                "final_equity": "10000",
                "trades": [],
            },
        )
        legacy_loaded = BacktestDBVSEntityMapper.dao_to_result(legacy_dao)
        assert legacy_loaded.portfolio_snapshots == []
        assert legacy_loaded.market_series == []

    def test_market_liquidity_estimator_and_fallback(self) -> None:
        empty = MarketLiquidityEstimator.estimate([])
        assert empty.used_volume_fallback is True
        assert empty.used_volatility_fallback is True

        deep_bars = _make_market_bars(30, base_price=50_000.0, volume=100.0, step_pct=0.01)
        deep = MarketLiquidityEstimator.estimate(deep_bars)
        assert deep.used_volume_fallback is False
        assert deep.used_volatility_fallback is False
        assert deep.avg_bar_notional_volume > 4_000_000.0
        assert deep.avg_volatility > 0.005

    def test_report_service_uses_observed_market_series_for_capacity(self) -> None:
        deep_result = BacktestResult(
            session_id="sess_btc",
            ticker_symbol="BTC_USD",
            initial_balance=Decimal("10000"),
            final_balance=Decimal("10200"),
            final_equity=Decimal("10200"),
            execution=ExecutionConfiguration(),
            market_series=_make_market_bars(30, base_price=50_000.0, volume=200.0, step_pct=0.004),
            trades=_make_trades("BTC_USD", count=12),
        )
        thin_result = BacktestResult(
            session_id="sess_thin",
            ticker_symbol="THIN_USD",
            initial_balance=Decimal("10000"),
            final_balance=Decimal("10200"),
            final_equity=Decimal("10200"),
            execution=ExecutionConfiguration(),
            market_series=_make_market_bars(30, base_price=10.0, volume=2000.0, step_pct=0.02),
            trades=_make_trades("THIN_USD", count=12),
        )

        deep_report = ResearchReportService(db_manager=_mock_db(deep_result)).build_report(
            "BTC_USD"
        )
        thin_report = ResearchReportService(db_manager=_mock_db(thin_result)).build_report(
            "THIN_USD"
        )

        assert deep_report.capacity is not None
        assert thin_report.capacity is not None
        assert (
            deep_report.capacity.tiers[-1].fill_rate_pct
            > thin_report.capacity.tiers[-1].fill_rate_pct
        )
        assert any("Derived bar liquidity" in note for note in deep_report.capacity.notes)

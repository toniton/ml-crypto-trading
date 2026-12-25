from __future__ import annotations

from contextlib import contextmanager
from decimal import Decimal
import math
from unittest.mock import MagicMock

import pytest

from api.interfaces.backtest_request import ExecutionConfiguration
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
from src.research.validation.return_frequency_estimator import ReturnFrequencyEstimator
from src.research.validation.return_series_inference import ReturnSeriesInference
from src.server.services.research_report_service import ResearchReportService


def _build_mock_db(bt_result: BacktestResult) -> MagicMock:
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


class TestReturnFrequencyEstimator:
    def test_estimates_hourly_and_daily_periods_per_year(self) -> None:
        base = 1_700_000_000.0
        hourly = [base + i * 3600.0 for i in range(25)]
        daily = [base + i * 86_400.0 for i in range(25)]

        assert ReturnFrequencyEstimator.estimate_from_timestamps(hourly) == pytest.approx(
            8766.0, rel=1e-3
        )
        assert ReturnFrequencyEstimator.estimate_from_timestamps(daily) == pytest.approx(
            365.25, rel=1e-3
        )

    def test_handles_millisecond_timestamps(self) -> None:
        base_ms = 1_700_000_000_000
        hourly_ms = [base_ms + i * 3_600_000 for i in range(20)]

        assert ReturnFrequencyEstimator.estimate_from_timestamps(
            hourly_ms
        ) == pytest.approx(8766.0, rel=1e-3)

    def test_falls_back_when_insufficient_timestamps(self) -> None:
        assert ReturnFrequencyEstimator.estimate_from_timestamps([1000.0]) == 365.0
        assert ReturnFrequencyEstimator.estimate_from_timestamps([]) == 365.0
        assert ReturnFrequencyEstimator.estimate_from_trades([]) == 365.0

    def test_estimates_trade_frequency_from_irregular_trades(self) -> None:
        base = 1_700_000_000.0
        trades = [
            Trade.create(
                ticker_symbol="BTC_USD",
                entry_order_uuid=f"e_{i}",
                exit_order_uuid=f"x_{i}",
                entry_price=Decimal("100"),
                exit_price=Decimal("101"),
                quantity=Decimal("1"),
                entry_fee=Decimal("0"),
                exit_fee=Decimal("0"),
                entry_timestamp=base + i * 86_400.0,
                exit_timestamp=base + i * 86_400.0 + 3600.0,
            )
            for i in range(11)
        ]

        ppy = ReturnFrequencyEstimator.estimate_from_trades(trades)
        assert ppy == pytest.approx(365.25, rel=1e-3)

    def test_inference_and_report_service_propagate_dynamic_periods_per_year(self) -> None:
        returns = [0.002 if i % 2 == 0 else -0.0005 for i in range(20)]
        inf_default = ReturnSeriesInference(bootstrap_samples=60, seed=5).evaluate(returns)
        inf_hourly = ReturnSeriesInference(bootstrap_samples=60, seed=5).evaluate(
            returns, periods_per_year=8766.0
        )

        assert inf_default.periods_per_year == pytest.approx(365.0)
        assert inf_hourly.periods_per_year == pytest.approx(8766.0)
        expected_ratio = math.sqrt(8766.0 / 365.0)
        assert inf_hourly.sharpe_ratio / inf_default.sharpe_ratio == pytest.approx(
            expected_ratio, rel=1e-3
        )

        base_ts = 1_700_000_000
        equity = 10_000.0
        snapshots: list[PortfolioSnapshot] = []
        for i in range(21):
            snapshots.append(
                PortfolioSnapshot(
                    timestamp=base_ts + i * 3600,
                    cash=Decimal(f"{equity:.4f}"),
                    positions={},
                    equity=Decimal(f"{equity:.4f}"),
                )
            )
            equity *= 1.002 if i % 2 == 0 else 0.9995

        trades = [
            Trade.create(
                ticker_symbol="BTC_USD",
                entry_order_uuid=f"e_{i}",
                exit_order_uuid=f"x_{i}",
                entry_price=Decimal("100"),
                exit_price=Decimal("101" if i % 3 != 0 else "99.5"),
                quantity=Decimal("1"),
                entry_fee=Decimal("0.1"),
                exit_fee=Decimal("0.1"),
                entry_timestamp=float(base_ts + i * 7200),
                exit_timestamp=float(base_ts + i * 7200 + 3600),
            )
            for i in range(10)
        ]
        bt_result = BacktestResult(
            session_id="sess_hourly",
            ticker_symbol="BTC_USD",
            initial_balance=Decimal("10000"),
            final_balance=Decimal(f"{equity:.4f}"),
            final_equity=Decimal(f"{equity:.4f}"),
            execution=ExecutionConfiguration(),
            portfolio_snapshots=snapshots,
            trades=trades,
        )

        service = ResearchReportService(db_manager=_build_mock_db(bt_result))
        report = service.build_report("BTC_USD")

        assert report.statistical_validation.inference is not None
        assert report.statistical_validation.inference.periods_per_year == pytest.approx(
            8766.0, rel=1e-2
        )
        assert report.robustness is not None
        assert report.capacity is not None

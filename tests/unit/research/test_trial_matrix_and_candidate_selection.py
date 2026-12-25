from __future__ import annotations

from contextlib import contextmanager
from decimal import Decimal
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
from src.server.services.research_report_service import ResearchReportService


def _make_snapshot_result(
    session_id: str,
    start_ts: int,
    step_returns: list[float],
    with_trade: bool = True,
) -> BacktestResult:
    equity = 10_000.0
    snapshots: list[PortfolioSnapshot] = []
    for i in range(len(step_returns) + 1):
        snapshots.append(
            PortfolioSnapshot(
                timestamp=start_ts + i * 3600,
                cash=Decimal(f"{equity:.4f}"),
                positions={},
                equity=Decimal(f"{equity:.4f}"),
            )
        )
        if i < len(step_returns):
            equity *= 1.0 + step_returns[i]
    trades: list[Trade] = []
    if with_trade:
        trades.append(
            Trade.create(
                ticker_symbol="BTC_USD",
                entry_order_uuid=f"e_{session_id}",
                exit_order_uuid=f"x_{session_id}",
                entry_price=Decimal("100"),
                exit_price=Decimal(f"{100.0 * (equity / 10_000.0):.4f}"),
                quantity=Decimal("1"),
                entry_fee=Decimal("0"),
                exit_fee=Decimal("0"),
                entry_timestamp=float(start_ts),
                exit_timestamp=float(start_ts + 3600),
            )
        )
    return BacktestResult(
        session_id=session_id,
        ticker_symbol="BTC_USD",
        initial_balance=Decimal("10000"),
        final_balance=Decimal(f"{equity:.4f}"),
        final_equity=Decimal(f"{equity:.4f}"),
        execution=ExecutionConfiguration(),
        portfolio_snapshots=snapshots,
        trades=trades,
    )


def _mock_db(
    experiment: dict,
    results_by_session: dict[str, BacktestResult],
) -> MagicMock:
    bt_repo = MagicMock()
    bt_repo.get_result.side_effect = results_by_session.get
    exp_repo = MagicMock()
    exp_repo.list_experiments.return_value = [experiment]
    exp_repo.get_experiment.return_value = experiment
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


class TestTrialMatrixAndCandidateSelection:
    def test_selects_winning_candidate_by_wf_oos_and_supports_explicit_override(self) -> None:
        base_ts = 1_700_000_000
        res_current = _make_snapshot_result(
            "s_cur", base_ts, [0.001, -0.002, 0.001, 0.001, -0.001, 0.001, 0.001, 0.0, 0.001]
        )
        res_tuned = _make_snapshot_result(
            "s_tuned", base_ts, [0.004, 0.002, 0.005, -0.001, 0.004, 0.003, 0.002, 0.005, 0.003]
        )
        res_alt = _make_snapshot_result(
            "s_alt", base_ts, [0.006, 0.004, 0.003, -0.001, 0.005, 0.004, 0.003, 0.004, 0.002]
        )
        experiment = {
            "ticker_symbol": "BTC_USD",
            "status": "COMPLETED",
            "base_commit_hash": "abc12345",
            "run_bindings": [
                {"candidate_id": "cand_current", "backtest_session_id": "s_cur"},
                {"candidate_id": "cand_tuned", "backtest_session_id": "s_tuned"},
                {"candidate_id": "cand_alt", "backtest_session_id": "s_alt"},
            ],
            "report": {
                "candidates": {
                    "cand_current": {"walk_forward": {"aggregate_oos_return_pct": 1.0}},
                    "cand_tuned": {"walk_forward": {"aggregate_oos_return_pct": 8.5}},
                    "cand_alt": {"walk_forward": {"aggregate_oos_return_pct": 3.2}},
                }
            },
        }
        service = ResearchReportService(
            db_manager=_mock_db(
                experiment,
                {"s_cur": res_current, "s_tuned": res_tuned, "s_alt": res_alt},
            )
        )

        default_report = service.build_report("BTC_USD")
        assert default_report.statistical_validation.selected_candidate_id == "cand_tuned"
        assert default_report.statistical_validation.source_run_id == "s_tuned"
        assert default_report.statistical_validation.pbo.available is True

        explicit_report = service.build_report("BTC_USD", candidate_id="cand_current")
        assert explicit_report.statistical_validation.selected_candidate_id == "cand_current"
        assert explicit_report.statistical_validation.source_run_id == "s_cur"

        missing_report = service.build_report("BTC_USD", candidate_id="cand_nonexistent")
        assert missing_report.statistical_validation.status == "UNAVAILABLE"

    def test_snapshot_matrix_intersects_timestamps_and_rejects_disjoint_series(self) -> None:
        base_ts = 1_700_000_000
        res_a = _make_snapshot_result(
            "s_a", base_ts, [0.01, -0.005, 0.012, 0.004, 0.008, -0.002, 0.01, 0.005, 0.003]
        )
        res_b_shifted = _make_snapshot_result(
            "s_b",
            base_ts + 2 * 3600,
            [0.002, 0.004, -0.003, 0.005, 0.001, 0.003, 0.002, 0.006, 0.004, 0.001, 0.002],
        )
        matrix = ResearchReportService._build_trial_matrix([res_a, res_b_shifted])  # pylint: disable=protected-access
        assert matrix is None

        res_c_overlap = _make_snapshot_result(
            "s_c",
            base_ts + 3600,
            [0.01, -0.005, 0.012, 0.004, 0.008, -0.002, 0.01, 0.005, 0.003],
        )
        aligned = ResearchReportService._build_trial_matrix([res_a, res_c_overlap])  # pylint: disable=protected-access
        assert aligned is not None
        assert len(aligned) == 8

    def test_trade_only_matrix_aligns_via_shared_calendar_buckets(self) -> None:
        base_ts = 1_700_000_000.0
        trades_a = [
            Trade.create(
                ticker_symbol="BTC_USD",
                entry_order_uuid=f"ea_{i}",
                exit_order_uuid=f"xa_{i}",
                entry_price=Decimal("100"),
                exit_price=Decimal("102"),
                quantity=Decimal("1"),
                entry_fee=Decimal("0"),
                exit_fee=Decimal("0"),
                entry_timestamp=base_ts + i * 86_400.0,
                exit_timestamp=base_ts + i * 86_400.0 + 3600.0,
            )
            for i in range(12)
        ]
        trades_b = [
            Trade.create(
                ticker_symbol="BTC_USD",
                entry_order_uuid=f"eb_{i}",
                exit_order_uuid=f"xb_{i}",
                entry_price=Decimal("100"),
                exit_price=Decimal("99" if i % 2 == 0 else "103"),
                quantity=Decimal("1"),
                entry_fee=Decimal("0"),
                exit_fee=Decimal("0"),
                entry_timestamp=base_ts + i * 86_400.0 + 1800.0,
                exit_timestamp=base_ts + i * 86_400.0 + 5400.0,
            )
            for i in range(12)
        ]
        res_a = BacktestResult(
            session_id="ta",
            ticker_symbol="BTC_USD",
            initial_balance=Decimal("10000"),
            final_balance=Decimal("10024"),
            final_equity=Decimal("10024"),
            execution=ExecutionConfiguration(),
            trades=trades_a,
        )
        res_b = BacktestResult(
            session_id="tb",
            ticker_symbol="BTC_USD",
            initial_balance=Decimal("10000"),
            final_balance=Decimal("10012"),
            final_equity=Decimal("10012"),
            execution=ExecutionConfiguration(),
            trades=trades_b,
        )

        matrix = ResearchReportService._build_trial_matrix([res_a, res_b])  # pylint: disable=protected-access
        assert matrix is not None
        assert len(matrix) == 12
        assert matrix[0][0] == pytest.approx(0.02)
        assert matrix[0][1] == pytest.approx(-0.01)

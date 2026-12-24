from __future__ import annotations

from contextlib import contextmanager
from decimal import Decimal
from unittest.mock import MagicMock

import numpy as np
import pytest

from api.interfaces.backtest_request import ExecutionConfiguration
from api.interfaces.research import (
    ClassifiedDriftReport,
    DriftCategory,
    DriftFinding,
    StatisticalValidationReport,
    StrategyResearchReport,
)
from api.interfaces.scorecard import StrategyScorecardResponse
from api.interfaces.trade import Trade
from src.backtest.analysis.drift_classifier import DriftClassifier
from src.backtest.analysis.drift_detector import DriftReport
from src.backtest.domain.result import BacktestResult, PortfolioSnapshot
from src.backtest.execution.slippage.market_impact_slippage import (
    MarketImpactSlippageModel,
)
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
from src.llm.tools.research_report_tool import ResearchReportTool
from src.llm.tools.tool_factory import ToolFactory
from src.research.capacity.capital_sensitivity_service import CapitalSensitivityService
from src.research.robustness.robustness_analyzer import RobustnessAnalyzer
from src.research.validation.deflated_sharpe_calculator import DeflatedSharpeCalculator
from src.research.validation.pbo_calculator import PboCalculator
from src.research.validation.placebo_test_runner import PlaceboTestRunner
from src.research.validation.return_series_inference import ReturnSeriesInference
from src.research.validation.statistical_validation_service import (
    StatisticalValidationService,
)
from src.server.services.research_report_service import ResearchReportService
from src.vcs.application.service import VCSService


def _make_trade(
    idx: int,
    gross_pnl: float,
    fees: float = 1.0,
    slippage: float = 0.5,
    quantity: float = 1.0,
    entry_price: float = 1000.0,
    regime: str = "TRENDING_UP",
    duration_seconds: float = 3600.0,
) -> Trade:
    net = gross_pnl - fees - slippage
    notional = entry_price * quantity
    return Trade(
        trade_id=f"tr_{idx}",
        ticker_symbol="BTC_USD",
        entry_order_uuid=f"e_{idx}",
        exit_order_uuid=f"x_{idx}",
        entry_price=Decimal(str(entry_price)),
        exit_price=Decimal(str(entry_price + gross_pnl / max(quantity, 1e-6))),
        quantity=Decimal(str(quantity)),
        gross_pnl=Decimal(str(gross_pnl)),
        fees=Decimal(str(fees)),
        net_pnl=Decimal(str(net)),
        return_pct=Decimal(str((net / max(notional, 1e-6)) * 100.0)),
        duration_seconds=duration_seconds,
        entry_timestamp=1_700_000_000.0 + idx * 3600.0,
        exit_timestamp=1_700_000_000.0 + idx * 3600.0 + duration_seconds,
        slippage=Decimal(str(slippage)),
        winning_strategy="TrendFollowingBuy",
        entry_regime=regime,
    )


class TestReturnSeriesInference:
    def test_positive_drift_series_has_significant_sharpe_and_valid_ci(self) -> None:
        rng = np.random.default_rng(7)
        returns = (0.004 + rng.normal(0.0, 0.01, size=120)).tolist()

        result = ReturnSeriesInference(bootstrap_samples=150, seed=7).evaluate(returns)

        assert result.sharpe_ratio > 2.0
        assert result.t_statistic > 2.0
        assert result.p_value < 0.05
        assert result.sharpe_ci.lower < result.sharpe_ratio < result.sharpe_ci.upper
        assert result.raw_sample_size == 120

    def test_autocorrelated_series_reduces_effective_sample_size(self) -> None:
        rng = np.random.default_rng(11)
        eps = rng.normal(0.0, 0.01, size=120)
        ar1 = np.zeros(120)
        for i in range(1, 120):
            ar1[i] = 0.75 * ar1[i - 1] + eps[i]

        result = ReturnSeriesInference(bootstrap_samples=100, seed=11).evaluate(ar1.tolist())

        assert result.lag1_autocorrelation > 0.5
        assert result.effective_sample_size < result.raw_sample_size * 0.5

    def test_raises_for_too_few_observations(self) -> None:
        with pytest.raises(ValueError, match="At least 5"):
            ReturnSeriesInference().evaluate([0.01, 0.02, -0.01])


class TestDeflatedSharpeAndPbo:
    def test_dsr_penalizes_large_trial_counts_and_adjusts_for_correlation(self) -> None:
        rng = np.random.default_rng(3)
        base = 0.002 + rng.normal(0.0, 0.01, size=100)
        inference = ReturnSeriesInference(bootstrap_samples=100, seed=3).evaluate(base.tolist())

        calc = DeflatedSharpeCalculator()
        dsr_1 = calc.calculate(inference, raw_trials=1)
        dsr_500 = calc.calculate(inference, raw_trials=500)

        assert dsr_500.deflated_sharpe_ratio < dsr_1.deflated_sharpe_ratio
        assert dsr_500.expected_max_sharpe > dsr_1.expected_max_sharpe

        # Highly correlated trials should yield N_eff << raw_trials
        correlated = np.column_stack([base + rng.normal(0.0, 0.0005, size=100) for _ in range(10)])
        dsr_corr = calc.calculate(inference, raw_trials=10, trial_return_matrix=correlated.tolist())
        assert dsr_corr.effective_trials < 3.0

    def test_pbo_is_low_when_one_trial_dominates_consistently(self) -> None:
        rng = np.random.default_rng(19)
        t_len = 120
        winner = 0.006 + rng.normal(0.0, 0.008, size=t_len)
        losers = [rng.normal(-0.001, 0.01, size=t_len) for _ in range(5)]
        matrix = np.column_stack([winner, *losers])

        res = PboCalculator(num_blocks=8, seed=19).calculate(matrix.tolist())

        assert res.available is True
        assert res.pbo is not None
        assert res.pbo < 0.25
        assert res.num_blocks == 8
        assert res.num_splits > 0


class TestPlaceboAndStatisticalValidationService:
    def test_placebo_runner_detects_real_edge_over_shuffled_controls(self) -> None:
        rng = np.random.default_rng(5)
        returns = (0.005 + rng.normal(0.0, 0.008, size=100)).tolist()

        res = PlaceboTestRunner(placebo_count=40, seed=5).run(returns)

        assert res.available is True
        assert res.outperformed_count >= 35
        assert res.empirical_p_value is not None and res.empirical_p_value < 0.10

    def test_validation_service_produces_full_report_and_handles_insufficient_data(self) -> None:
        svc = StatisticalValidationService(placebo_count=20, bootstrap_samples=80, seed=9)
        short = svc.validate("BTC_USD", [0.01, -0.01])
        assert short.status == "INSUFFICIENT_DATA"
        assert short.outstanding_requirements

        rng = np.random.default_rng(9)
        returns = (0.004 + rng.normal(0.0, 0.01, size=90)).tolist()
        report = svc.validate("BTC_USD", returns, raw_trials=10, source_run_id="bt_1")
        assert report.status == "SUFFICIENT"
        assert report.inference is not None
        assert report.deflated_sharpe is not None
        assert report.model_dump()["placebo"]["available"] is True


class TestRobustnessAndCapitalCapacity:
    def test_robustness_cost_stress_and_regime_concentration(self) -> None:
        trades = [
            _make_trade(i, gross_pnl=30.0 if i % 3 != 0 else -10.0, fees=4.0, slippage=1.0, regime="TRENDING_UP")
            for i in range(15)
        ]
        report = RobustnessAnalyzer().analyze(trades, initial_balance=10_000.0)

        assert len(report.cost_stress) == 4
        assert report.cost_stress[0].net_return_pct > report.cost_stress[-1].net_return_pct
        assert report.break_even_cost_multiplier is not None and report.break_even_cost_multiplier > 1.0
        assert report.regime_concentration_pct == 100.0
        assert report.dominant_regime == "TRENDING_UP"

    def test_capital_capacity_degrades_with_capital_under_market_impact(self) -> None:
        trades = [
            _make_trade(i, gross_pnl=25.0 if i % 4 != 0 else -8.0, fees=1.0, quantity=2.0, entry_price=1000.0)
            for i in range(24)
        ]
        impact = MarketImpactSlippageModel(
            half_spread_bps=2.0,
            impact_coefficient=1.2,
            default_volatility=0.02,
            max_participation_rate=0.05,
        )
        service = CapitalSensitivityService(impact_model=impact, target_sharpe_floor=0.5)
        report = service.evaluate(
            ticker_symbol="BTC_USD",
            trades=trades,
            base_initial_balance=10_000.0,
            avg_bar_notional_volume=200_000.0,
            capital_tiers=[5_000.0, 25_000.0, 100_000.0, 500_000.0],
        )

        assert len(report.tiers) == 4
        assert report.tiers[-1].avg_slippage_bps >= report.tiers[0].avg_slippage_bps
        assert report.tiers[-1].fill_rate_pct < report.tiers[0].fill_rate_pct
        assert report.tiers[0].net_return_pct > report.tiers[-1].net_return_pct


class TestDriftClassifierAndTool:
    def test_drift_classifier_identifies_all_drift_categories_and_quantiles(self) -> None:
        drift = DriftReport(
            ticker_symbol="BTC_USD",
            simulated_fill_count=10,
            live_fill_count=7,
            simulated_quantity=Decimal("10"),
            live_quantity=Decimal("7"),
            simulated_average_price=Decimal("100.0"),
            live_average_price=Decimal("102.0"),
            fill_count_drift=-3,
            quantity_drift=Decimal("-3"),
            price_drift=Decimal("2.0"),
            drifted=True,
            simulated_fees=Decimal("10.0"),
            live_fees=Decimal("15.0"),
            fee_drift=Decimal("5.0"),
        )
        live_trades = [
            _make_trade(
                i,
                gross_pnl=10.0,
                quantity=float(i + 1),
                slippage=float(i + 1) * 0.5,
                regime="HIGH_VOLATILITY",
                duration_seconds=1800.0 + i * 100.0,
            )
            for i in range(6)
        ]
        sim_trades = [
            _make_trade(i, gross_pnl=15.0, regime="TRENDING_UP", duration_seconds=3600.0)
            for i in range(6)
        ]

        classified = DriftClassifier.classify(
            drift_report=drift,
            live_trades=live_trades,
            simulated_trades=sim_trades,
            running_commit_hash="aaaa1111bbbb2222",
            validated_commit_hash="cccc3333dddd4444",
        )

        assert classified.drifted is True
        expected = {
            DriftCategory.CONFIG_DRIFT,
            DriftCategory.SIGNAL_DRIFT,
            DriftCategory.EXECUTION_DRIFT,
            DriftCategory.COST_DRIFT,
            DriftCategory.MARKET_DRIFT,
            DriftCategory.CAPACITY_DRIFT,
        }
        assert expected.issubset(set(classified.categories))
        assert len(classified.distributions) == 2

    def test_drift_classifier_preserves_trade_return_pct_scale(self) -> None:
        live_trade = Trade.create(
            ticker_symbol="BTC_USD",
            entry_order_uuid="le1",
            exit_order_uuid="lx1",
            entry_price=Decimal("100"),
            exit_price=Decimal("105"),
            quantity=Decimal("1"),
            entry_fee=Decimal("0"),
            exit_fee=Decimal("0"),
            entry_timestamp=1000.0,
            exit_timestamp=4600.0,
        )
        sim_trade = Trade.create(
            ticker_symbol="BTC_USD",
            entry_order_uuid="se1",
            exit_order_uuid="sx1",
            entry_price=Decimal("100"),
            exit_price=Decimal("97.5"),
            quantity=Decimal("1"),
            entry_fee=Decimal("0"),
            exit_fee=Decimal("0"),
            entry_timestamp=1000.0,
            exit_timestamp=4600.0,
        )

        classified = DriftClassifier.classify(
            live_trades=[live_trade],
            simulated_trades=[sim_trade],
        )

        ret_dist = next(
            d for d in classified.distributions if d.metric == "trade_return_pct"
        )
        assert ret_dist.live_p50 == pytest.approx(5.0)
        assert ret_dist.simulated_p50 == pytest.approx(-2.5)

    def test_research_report_tool_formats_summary(self) -> None:
        svc = StatisticalValidationService(placebo_count=20, bootstrap_samples=80, seed=1)
        rng = np.random.default_rng(1)
        sv = svc.validate("BTC_USD", (0.004 + rng.normal(0.0, 0.01, size=60)).tolist(), raw_trials=5)
        mock_report_service = MagicMock(spec=ResearchReportService)
        mock_report_service.build_report.return_value = StrategyResearchReport(
            ticker_symbol="BTC_USD",
            statistical_validation=sv,
            assessment=sv.assessment,
            outstanding_requirements=sv.outstanding_requirements,
        )

        tool = ResearchReportTool(research_report_service=mock_report_service)
        output = tool.invoke({"ticker_symbol": "BTC_USD"})
        assert "Strategy Research Report [BTC_USD]" in output
        assert "Deflated Sharpe Ratio" in output

    def test_student_t_p_value_matches_finite_sample_critical_values(self) -> None:
        # pylint: disable=protected-access
        assert abs(ReturnSeriesInference._two_sided_student_t_p_value(2.776445, 4.0) - 0.05) < 1e-5
        assert abs(ReturnSeriesInference._two_sided_student_t_p_value(2.228139, 10.0) - 0.05) < 1e-5

    def test_placebo_runner_falls_back_when_market_length_mismatches_strategy(self) -> None:
        runner = PlaceboTestRunner(placebo_count=20, seed=7)
        strat = [0.01, -0.005, 0.02, 0.015, -0.01, 0.008, 0.012, 0.004, 0.009, 0.011]
        mkt = [0.005] * 25
        pos = [1.0] * 25
        res = runner.run(strat, market_returns=mkt, positions=pos)
        assert res.available is True
        assert "block sign-flip" in res.note

    def test_validation_service_returns_insufficient_data_when_nans_reduce_finite_count(self) -> None:
        svc = StatisticalValidationService(bootstrap_samples=50, placebo_count=20, seed=7)
        report = svc.validate("BTC_USD", [0.01, 0.02, float("nan"), 0.03, 0.01])
        assert report.status == "INSUFFICIENT_DATA"
        assert "4 finite return observation" in report.assessment

    def test_pbo_large_num_blocks_samples_without_materializing_all_splits(self) -> None:
        rng = np.random.default_rng(123)
        matrix = rng.normal(0.001, 0.01, size=(120, 4))
        calc = PboCalculator(num_blocks=30, max_splits=32, seed=7)
        result = calc.calculate(matrix)
        assert result.available is True
        assert result.num_blocks == 30
        assert result.num_splits == 32

    def test_pbo_identical_trials_use_average_rank_and_avoid_false_100pct_pbo(self) -> None:
        rng = np.random.default_rng(42)
        col = rng.normal(0.002, 0.01, size=48)
        matrix = np.column_stack([col, col, col, col])
        result = PboCalculator(num_blocks=8, max_splits=32, seed=7).calculate(matrix)
        assert result.available is True
        assert result.pbo == 0.0

    def test_placebo_runner_falls_back_when_market_or_positions_contain_non_finite(self) -> None:
        runner = PlaceboTestRunner(placebo_count=20, seed=7)
        strat = [0.01, -0.005, 0.02, 0.015, -0.01, 0.008, 0.012, 0.004, 0.009, 0.011]
        mkt = [0.01, float("nan"), 0.02, 0.015, -0.01, 0.008, 0.012, 0.004, 0.009, 0.011]
        pos = [1.0] * 10
        res = runner.run(strat, market_returns=mkt, positions=pos)
        assert res.available is True
        assert "block sign-flip" in res.note

    def test_robustness_analyzer_normalizes_negative_sell_slippage_to_positive_cost(self) -> None:
        trades = [
            _make_trade(i, gross_pnl=10.0, fees=1.0, slippage=-2.0)
            for i in range(6)
        ]
        report = RobustnessAnalyzer().analyze(
            trades, initial_balance=1000.0
        )
        returns = [pt.net_return_pct for pt in report.cost_stress]
        assert returns[0] > returns[1] > returns[2]

    @staticmethod
    def _mock_db_manager(bt_repo: MagicMock, exp_repo: MagicMock, trade_repo: MagicMock) -> MagicMock:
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

    def test_research_report_service_uses_snapshots_filters_ticker_and_classifies_full_drift(self) -> None:
        snapshots = [
            PortfolioSnapshot(
                timestamp=1000 + i * 60,
                cash=Decimal(str(10_000 + i * 50)),
                positions={},
                equity=Decimal(str(10_000 + i * 50)),
            )
            for i in range(8)
        ]
        sim_trades = [_make_trade(i, gross_pnl=25.0, regime="TRENDING_UP") for i in range(6)]
        bt_result = BacktestResult(
            session_id="sess_btc",
            ticker_symbol="BTC_USD",
            initial_balance=Decimal("10000"),
            final_balance=Decimal("10350"),
            final_equity=Decimal("10350"),
            execution=ExecutionConfiguration(),
            portfolio_snapshots=snapshots,
            trades=sim_trades,
        )
        returns = ResearchReportService._extract_return_series(bt_result)  # pylint: disable=protected-access
        assert len(returns) == 7

        bt_repo = MagicMock()
        bt_repo.get_result.return_value = bt_result
        exp_repo = MagicMock()
        exp_repo.list_experiments.return_value = [
            {"ticker_symbol": "ETH_USD", "status": "COMPLETED", "run_bindings": [{"backtest_session_id": "eth_1"}]},
            {
                "ticker_symbol": "BTC_USD",
                "status": "COMPLETED",
                "base_commit_hash": "validated_abc1234",
                "run_bindings": [{"backtest_session_id": "sess_btc"}],
            },
        ]
        trade_repo = MagicMock()
        trade_repo.get_recent_by_ticker_symbol.return_value = [
            _make_trade(i, gross_pnl=10.0, slippage=2.0, regime="RANGING") for i in range(4)
        ]
        db_manager = self._mock_db_manager(bt_repo, exp_repo, trade_repo)
        vcs = MagicMock(spec=VCSService)
        vcs.resolve_commit_hash.return_value = "running_def5678"
        drift_report = DriftReport(
            ticker_symbol="BTC_USD",
            simulated_fill_count=5,
            live_fill_count=3,
            simulated_quantity=Decimal("5"),
            live_quantity=Decimal("3"),
            simulated_average_price=Decimal("100"),
            live_average_price=Decimal("100"),
            fill_count_drift=-2,
            quantity_drift=Decimal("-2"),
            price_drift=Decimal("0"),
            drifted=True,
        )
        drift_fn = MagicMock(return_value=drift_report)

        service = ResearchReportService(
            db_manager=db_manager,
            drift_detect_fn=drift_fn,
            vcs_service=vcs,
        )
        report = service.build_report("BTC_USD")

        exp_repo.list_experiments.assert_called_once_with(limit=ResearchReportService.SESSION_SCAN_LIMIT)
        trade_repo.get_recent_by_ticker_symbol.assert_called_once_with(
            "BTC_USD",
            limit=ResearchReportService.LIVE_TRADE_LIMIT,
        )
        drift_fn.assert_called_once_with("BTC_USD", commit_hash="running_def5678")
        assert report.drift_classification is not None
        categories = set(report.drift_classification.categories)
        assert DriftCategory.SIGNAL_DRIFT in categories
        assert DriftCategory.CONFIG_DRIFT in categories

    def test_research_report_service_does_not_fallback_when_explicit_experiment_missing(self) -> None:
        bt_repo = MagicMock()
        exp_repo = MagicMock()
        exp_repo.get_experiment.return_value = None
        trade_repo = MagicMock()
        trade_repo.get_recent_by_ticker_symbol.return_value = []
        db_manager = self._mock_db_manager(bt_repo, exp_repo, trade_repo)

        service = ResearchReportService(db_manager=db_manager)
        report = service.build_report("BTC_USD", experiment_id="exp_unknown")

        assert report.statistical_validation.status == "UNAVAILABLE"
        bt_repo.list_sessions.assert_not_called()

    def test_research_report_service_rejects_mismatched_ticker_on_explicit_experiment(self) -> None:
        eth_result = BacktestResult(
            session_id="sess_eth",
            ticker_symbol="ETH_USD",
            initial_balance=Decimal("10000"),
            final_balance=Decimal("10200"),
            final_equity=Decimal("10200"),
            execution=ExecutionConfiguration(),
            trades=[_make_trade(i, gross_pnl=10.0) for i in range(6)],
        )
        bt_repo = MagicMock()
        bt_repo.get_result.return_value = eth_result
        exp_repo = MagicMock()
        exp_repo.get_experiment.return_value = {
            "ticker_symbol": "ETH_USD",
            "status": "COMPLETED",
            "run_bindings": [{"backtest_session_id": "sess_eth"}],
        }
        trade_repo = MagicMock()
        trade_repo.get_recent_by_ticker_symbol.return_value = []
        db_manager = self._mock_db_manager(bt_repo, exp_repo, trade_repo)

        service = ResearchReportService(db_manager=db_manager)
        report = service.build_report("BTC_USD", experiment_id="exp_eth_only")

        assert report.statistical_validation.status == "UNAVAILABLE"
        bt_repo.list_sessions.assert_not_called()

    def test_drift_classifier_classifies_quantity_only_replay_drift(self) -> None:
        drift = DriftReport(
            ticker_symbol="BTC_USD",
            simulated_fill_count=5,
            live_fill_count=5,
            simulated_quantity=Decimal("5.0"),
            live_quantity=Decimal("5.25"),
            simulated_average_price=Decimal("100.0"),
            live_average_price=Decimal("100.0"),
            fill_count_drift=0,
            quantity_drift=Decimal("0.25"),
            price_drift=Decimal("0"),
            drifted=True,
        )
        classified = DriftClassifier.classify(drift_report=drift)

        assert classified.drifted is True
        assert DriftCategory.SIGNAL_DRIFT in classified.categories
        signal_finding = next(
            f for f in classified.findings if f.category == DriftCategory.SIGNAL_DRIFT
        )
        assert signal_finding.metric_value == pytest.approx(5.25)
        assert signal_finding.expected_value == pytest.approx(5.0)

    def test_scorecard_response_excludes_research_report_and_tool_factory_wires_tool(self) -> None:
        schema_props = StrategyScorecardResponse.model_json_schema()["properties"]
        assert "research_report" not in schema_props
        mock_report_service = MagicMock(spec=ResearchReportService)
        research_tools = ToolFactory.build_research_tools(mock_report_service)
        assert "get_research_report" in research_tools

    def test_research_report_service_filters_evidence_by_requested_commit(self) -> None:
        snapshots = [
            PortfolioSnapshot(
                timestamp=1000 + i * 60,
                cash=Decimal(str(10_000 + i * 30)),
                positions={},
                equity=Decimal(str(10_000 + i * 30)),
            )
            for i in range(8)
        ]
        res_old = BacktestResult(
            session_id="sess_aaa",
            ticker_symbol="BTC_USD",
            initial_balance=Decimal("10000"),
            final_balance=Decimal("10210"),
            final_equity=Decimal("10210"),
            execution=ExecutionConfiguration(),
            portfolio_snapshots=snapshots,
            trades=[_make_trade(i, gross_pnl=15.0) for i in range(6)],
        )
        res_new = BacktestResult(
            session_id="sess_bbb",
            ticker_symbol="BTC_USD",
            initial_balance=Decimal("10000"),
            final_balance=Decimal("10300"),
            final_equity=Decimal("10300"),
            execution=ExecutionConfiguration(),
            portfolio_snapshots=snapshots,
            trades=[_make_trade(i, gross_pnl=20.0) for i in range(6)],
        )
        bt_repo = MagicMock()
        bt_repo.get_result.side_effect = {"sess_aaa": res_old, "sess_bbb": res_new}.get
        bt_repo.list_sessions.return_value = []
        exp_repo = MagicMock()
        exp_repo.list_experiments.return_value = [
            {
                "ticker_symbol": "BTC_USD",
                "status": "COMPLETED",
                "base_commit_hash": "bbb2222cccc3333",
                "run_bindings": [{"backtest_session_id": "sess_bbb"}],
            },
            {
                "ticker_symbol": "BTC_USD",
                "status": "COMPLETED",
                "base_commit_hash": "aaa1111dddd4444",
                "run_bindings": [{"backtest_session_id": "sess_aaa"}],
            },
        ]
        exp_repo.get_experiment.return_value = {
            "ticker_symbol": "BTC_USD",
            "status": "COMPLETED",
            "base_commit_hash": "bbb2222cccc3333",
            "run_bindings": [{"backtest_session_id": "sess_bbb"}],
        }
        trade_repo = MagicMock()
        trade_repo.get_recent_by_ticker_symbol.return_value = []
        db_manager = self._mock_db_manager(bt_repo, exp_repo, trade_repo)

        service = ResearchReportService(db_manager=db_manager)
        matched = service.build_report("BTC_USD", commit_hash="aaa1111")
        assert matched.statistical_validation.source_run_id == "sess_aaa"
        assert matched.commit_hash == "aaa1111dddd4444"
        assert matched.drift_classification is None

        missing = service.build_report("BTC_USD", commit_hash="deadbeef")
        assert missing.statistical_validation.status == "UNAVAILABLE"

        mismatched_explicit = service.build_report(
            "BTC_USD",
            experiment_id="exp_bbb",
            commit_hash="aaa1111",
        )
        assert mismatched_explicit.statistical_validation.status == "UNAVAILABLE"

    def test_research_report_service_rejects_non_completed_explicit_experiment(self) -> None:
        bt_repo = MagicMock()
        exp_repo = MagicMock()
        exp_repo.get_experiment.return_value = {
            "ticker_symbol": "BTC_USD",
            "status": "RUNNING",
            "base_commit_hash": "abc1234",
            "run_bindings": [{"backtest_session_id": "sess_partial"}],
        }
        trade_repo = MagicMock()
        trade_repo.get_recent_by_ticker_symbol.return_value = []
        db_manager = self._mock_db_manager(bt_repo, exp_repo, trade_repo)

        service = ResearchReportService(db_manager=db_manager)
        report = service.build_report("BTC_USD", experiment_id="exp_running")

        assert report.statistical_validation.status == "UNAVAILABLE"
        bt_repo.get_result.assert_not_called()
        bt_repo.list_sessions.assert_not_called()

    def test_extract_return_series_converts_trade_return_pct_to_decimals(self) -> None:
        t1 = Trade.create(
            ticker_symbol="BTC_USD",
            entry_order_uuid="e1",
            exit_order_uuid="x1",
            entry_price=Decimal("100"),
            exit_price=Decimal("105"),
            quantity=Decimal("1"),
            entry_fee=Decimal("0"),
            exit_fee=Decimal("0"),
            entry_timestamp=1000.0,
            exit_timestamp=2000.0,
        )
        t2 = Trade.create(
            ticker_symbol="BTC_USD",
            entry_order_uuid="e2",
            exit_order_uuid="x2",
            entry_price=Decimal("100"),
            exit_price=Decimal("97.5"),
            quantity=Decimal("1"),
            entry_fee=Decimal("0"),
            exit_fee=Decimal("0"),
            entry_timestamp=3000.0,
            exit_timestamp=4000.0,
        )
        result = BacktestResult(
            session_id="sess_trades",
            ticker_symbol="BTC_USD",
            initial_balance=Decimal("10000"),
            final_balance=Decimal("10250"),
            final_equity=Decimal("10250"),
            execution=ExecutionConfiguration(),
            portfolio_snapshots=[],
            trades=[t1, t2],
        )

        returns = ResearchReportService._extract_return_series(result)  # pylint: disable=protected-access
        assert returns == pytest.approx([0.05, -0.025])

    def test_research_report_tool_renders_drift_classification(self) -> None:
        mock_report_service = MagicMock(spec=ResearchReportService)
        mock_report_service.build_report.return_value = StrategyResearchReport(
            ticker_symbol="BTC_USD",
            statistical_validation=StatisticalValidationReport(
                ticker_symbol="BTC_USD",
                status="SUFFICIENT",
                assessment="Validated.",
            ),
            drift_classification=ClassifiedDriftReport(
                drifted=True,
                categories=[DriftCategory.SIGNAL_DRIFT, DriftCategory.COST_DRIFT],
                findings=[
                    DriftFinding(
                        category=DriftCategory.SIGNAL_DRIFT,
                        severity="WARNING",
                        summary="Fill count diverged by -2.",
                    ),
                ],
            ),
            assessment="Validated.",
        )

        tool = ResearchReportTool(research_report_service=mock_report_service)
        output = tool.invoke({"ticker_symbol": "BTC_USD"})
        assert "Drift: detected (categories=SIGNAL_DRIFT, COST_DRIFT)" in output
        assert "[WARNING] Fill count diverged by -2." in output

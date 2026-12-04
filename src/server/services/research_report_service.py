from __future__ import annotations

from typing import Optional, Sequence

import numpy as np

from api.interfaces.research import (
    CapitalCapacityReport,
    ClassifiedDriftReport,
    StatisticalValidationReport,
    StrategyResearchReport,
)
from src.backtest.analysis.drift_classifier import DriftClassifier
from src.backtest.domain.result import BacktestResult
from src.core.interfaces.database_manager import DatabaseManager
from src.core.interfaces.execution_status import ExecutionStatus
from src.database.repositories.providers.postgres_backtest_repository import (
    PostgresBacktestRepository,
)
from src.database.repositories.providers.postgres_experiment_repository import (
    PostgresExperimentRepository,
)
from src.database.repositories.providers.postgres_trade_repository import (
    PostgresTradeRepository,
)
from src.logging.application_logging_mixin import ApplicationLoggingMixin
from src.research.capacity.capital_sensitivity_service import CapitalSensitivityService
from src.research.robustness.robustness_analyzer import RobustnessAnalyzer
from src.research.validation.statistical_validation_service import (
    StatisticalValidationService,
)


class ResearchReportService(ApplicationLoggingMixin):
    """Builds unified StrategyResearchReport combining validation, robustness, capacity, and drift."""

    SESSION_SCAN_LIMIT = 50

    def __init__(
        self,
        db_manager: DatabaseManager,
        validation_service: Optional[StatisticalValidationService] = None,
        robustness_analyzer: Optional[RobustnessAnalyzer] = None,
        capacity_service: Optional[CapitalSensitivityService] = None,
    ) -> None:
        self._db_manager = db_manager
        self._validation = validation_service or StatisticalValidationService()
        self._robustness = robustness_analyzer or RobustnessAnalyzer()
        self._capacity = capacity_service or CapitalSensitivityService()

    def build_report(
        self,
        ticker_symbol: str,
        experiment_id: Optional[str] = None,
        commit_hash: Optional[str] = None,
        capital_tiers: Optional[Sequence[float]] = None,
    ) -> StrategyResearchReport:
        """Build a full StrategyResearchReport for the given asset symbol."""
        primary_result, trial_matrix, raw_trials = self._load_backtest_evidence(
            ticker_symbol, experiment_id
        )
        live_trades = self._load_live_trades(ticker_symbol)

        if primary_result is None:
            empty_validation = StatisticalValidationReport(
                ticker_symbol=ticker_symbol,
                status="UNAVAILABLE",
                assessment=f"No completed backtest results found for {ticker_symbol}.",
                outstanding_requirements=[
                    f"Run a backtest or experiment for {ticker_symbol} to generate statistical validation."
                ],
            )
            return StrategyResearchReport(
                ticker_symbol=ticker_symbol,
                commit_hash=commit_hash,
                statistical_validation=empty_validation,
                assessment=empty_validation.assessment,
                outstanding_requirements=list(empty_validation.outstanding_requirements),
            )

        returns = self._extract_return_series(primary_result)
        validation = self._validation.validate(
            ticker_symbol=ticker_symbol,
            returns=returns,
            raw_trials=raw_trials,
            trial_return_matrix=trial_matrix,
            source_run_id=primary_result.session_id,
        )
        initial_balance = float(primary_result.initial_balance)
        robustness = self._robustness.analyze(primary_result.trades, initial_balance=initial_balance)
        capacity = self._capacity.evaluate(
            ticker_symbol=ticker_symbol,
            trades=primary_result.trades,
            base_initial_balance=initial_balance,
            capital_tiers=capital_tiers or CapitalSensitivityService.DEFAULT_CAPITAL_TIERS,
        )
        drift_classification: Optional[ClassifiedDriftReport] = None
        if live_trades:
            drift_classification = DriftClassifier.classify(
                live_trades=live_trades,
                simulated_trades=primary_result.trades,
                running_commit_hash=commit_hash,
            )

        outstanding = list(validation.outstanding_requirements)
        outstanding.extend(robustness.notes)
        if capacity.max_practical_capital is None and capacity.tiers:
            outstanding.append("Strategy did not meet the Sharpe floor at any modeled capital tier.")
        if not live_trades:
            outstanding.append("Accumulate live trading observations to evaluate live-vs-backtest drift.")
        elif drift_classification and drift_classification.findings:
            for finding in drift_classification.findings:
                outstanding.append(f"{finding.category.value}: {finding.summary}")

        return StrategyResearchReport(
            ticker_symbol=ticker_symbol,
            commit_hash=commit_hash,
            statistical_validation=validation,
            robustness=robustness,
            capacity=capacity,
            drift_classification=drift_classification,
            assessment=validation.assessment,
            outstanding_requirements=outstanding,
        )

    def evaluate_capacity(
        self,
        ticker_symbol: str,
        capital_tiers: Optional[Sequence[float]] = None,
        avg_bar_notional_volume: float = CapitalSensitivityService.DEFAULT_BAR_NOTIONAL_VOLUME,
        avg_volatility: float = 0.015,
    ) -> CapitalCapacityReport:
        """Run a custom capital-sensitivity ladder against the latest completed backtest."""
        primary_result, _, _ = self._load_backtest_evidence(ticker_symbol, experiment_id=None)
        if primary_result is None:
            return CapitalCapacityReport(
                ticker_symbol=ticker_symbol,
                notes=[f"No completed backtest found for {ticker_symbol}."],
            )
        return self._capacity.evaluate(
            ticker_symbol=ticker_symbol,
            trades=primary_result.trades,
            base_initial_balance=float(primary_result.initial_balance),
            avg_bar_notional_volume=avg_bar_notional_volume,
            avg_volatility=avg_volatility,
            capital_tiers=capital_tiers or CapitalSensitivityService.DEFAULT_CAPITAL_TIERS,
        )

    def _load_backtest_evidence(
        self,
        ticker_symbol: str,
        experiment_id: Optional[str],
    ) -> tuple[Optional[BacktestResult], Optional[list[list[float]]], int]:
        with self._db_manager.get_unit_of_work() as uow:
            bt_repo = uow.get_repository(PostgresBacktestRepository)
            exp_repo = uow.get_repository(PostgresExperimentRepository)

            candidate_results: list[BacktestResult] = []
            raw_trials = 1

            exp = None
            if experiment_id:
                exp = exp_repo.get_experiment(experiment_id)
            else:
                exps = exp_repo.list_experiments(ticker_symbol=ticker_symbol, limit=10)
                exp = next((e for e in exps if e.get("status") == "COMPLETED"), None)

            if exp:
                bindings = exp.get("run_bindings") or []
                raw_trials = max(1, len(bindings))
                for binding in bindings:
                    sid = binding.get("backtest_session_id")
                    if sid:
                        res = bt_repo.get_result(sid)
                        if res is not None:
                            candidate_results.append(res)

            if not candidate_results:
                sessions = bt_repo.list_sessions(limit=self.SESSION_SCAN_LIMIT)
                for session in sessions:
                    if (
                        session.status == ExecutionStatus.COMPLETED
                        and session.ticker_symbol == ticker_symbol
                    ):
                        res = bt_repo.get_result(session.id)
                        if res is not None:
                            candidate_results.append(res)
                            break

        if not candidate_results:
            return None, None, 1

        primary = candidate_results[0]
        trial_matrix = self._build_trial_matrix(candidate_results)
        return primary, trial_matrix, max(raw_trials, len(candidate_results))

    def _load_live_trades(self, ticker_symbol: str) -> list:
        try:
            with self._db_manager.get_unit_of_work() as uow:
                trade_repo = uow.get_repository(PostgresTradeRepository)
                return list(trade_repo.get_trades(ticker_symbol=ticker_symbol, limit=200))
        except Exception:  # pylint: disable=broad-except
            self.app_logger.debug("Could not load live trades for %s research report", ticker_symbol)
            return []

    @staticmethod
    def _extract_return_series(result: BacktestResult) -> list[float]:
        if result.equity_curve and len(result.equity_curve) >= 6:
            equities = np.array([float(pt.equity) for pt in result.equity_curve], dtype=np.float64)
            prev = equities[:-1]
            curr = equities[1:]
            valid = prev > 1e-9
            rets = np.where(valid, (curr - prev) / np.where(valid, prev, 1.0), 0.0)
            return [float(x) for x in rets]
        return [float(t.return_pct) for t in result.trades]

    @classmethod
    def _build_trial_matrix(cls, results: list[BacktestResult]) -> Optional[list[list[float]]]:
        if len(results) < 2:
            return None
        series_list = [cls._extract_return_series(r) for r in results]
        min_len = min(len(s) for s in series_list)
        if min_len < 8:
            return None
        matrix = np.column_stack([np.asarray(s[:min_len], dtype=np.float64) for s in series_list])
        return matrix.tolist()

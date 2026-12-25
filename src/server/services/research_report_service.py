from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional, Sequence

import numpy as np

from api.interfaces.research import (
    CapitalCapacityReport,
    ClassifiedDriftReport,
    StatisticalValidationReport,
    StrategyResearchReport,
)
from src.backtest.analysis.drift_classifier import DriftClassifier
from src.backtest.analysis.drift_detector import DriftReport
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
from src.research.capacity.market_liquidity_estimator import MarketLiquidityEstimator
from src.research.governance import CampaignTrialLedger
from src.research.robustness.robustness_analyzer import RobustnessAnalyzer
from src.research.validation.return_frequency_estimator import (
    ReturnFrequencyEstimator,
)
from src.research.validation.statistical_validation_service import (
    StatisticalValidationService,
)
from src.research.validation.strategy_series_extractor import (
    StrategySeriesExtractor,
)
from src.vcs.application.service import VCSService
from src.vcs.domain.exceptions import VcsError


@dataclass(frozen=True)
class LoadedBacktestEvidence:
    """Resolved primary candidate result and aligned multi-trial matrix."""

    primary_result: Optional[BacktestResult]
    selected_candidate_id: Optional[str]
    trial_matrix: Optional[list[list[float]]]
    raw_trials: int
    validated_commit: Optional[str]
    campaign_id: Optional[str] = None
    total_campaign_trials: Optional[int] = None
    failed_or_cancelled_trials: int = 0


class ResearchReportService(ApplicationLoggingMixin):
    """Builds unified StrategyResearchReport combining validation, robustness, capacity, and drift."""

    SESSION_SCAN_LIMIT = 50
    LIVE_TRADE_LIMIT = 200

    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        db_manager: DatabaseManager,
        validation_service: Optional[StatisticalValidationService] = None,
        robustness_analyzer: Optional[RobustnessAnalyzer] = None,
        capacity_service: Optional[CapitalSensitivityService] = None,
        drift_detect_fn: Optional[Callable[..., Optional[DriftReport]]] = None,
        vcs_service: Optional[VCSService] = None,
    ) -> None:
        self._db_manager = db_manager
        self._validation = validation_service or StatisticalValidationService()
        self._robustness = robustness_analyzer or RobustnessAnalyzer()
        self._capacity = capacity_service or CapitalSensitivityService()
        self._drift_detect_fn = drift_detect_fn
        self._vcs_service = vcs_service

    def build_report(  # pylint: disable=too-many-locals
        self,
        ticker_symbol: str,
        experiment_id: Optional[str] = None,
        commit_hash: Optional[str] = None,
        capital_tiers: Optional[Sequence[float]] = None,
        candidate_id: Optional[str] = None,
    ) -> StrategyResearchReport:
        """Build a full StrategyResearchReport for the given asset symbol."""
        requested_commit = commit_hash.strip() if commit_hash else None
        requested_candidate = candidate_id.strip() if candidate_id else None
        evidence = self._load_backtest_evidence(
            ticker_symbol,
            experiment_id,
            commit_hash=requested_commit,
            candidate_id=requested_candidate,
        )
        primary_result = evidence.primary_result
        validated_commit = evidence.validated_commit
        running_commit = (
            validated_commit
            if requested_commit and validated_commit
            else (requested_commit or self._resolve_running_commit())
        )
        live_trades = self._load_live_trades(ticker_symbol)

        if primary_result is None:
            reason = (
                f"Candidate '{requested_candidate}' not found in completed backtest "
                f"results for {ticker_symbol}."
                if requested_candidate
                else f"No completed backtest results found for {ticker_symbol}."
            )
            empty_validation = StatisticalValidationReport(
                ticker_symbol=ticker_symbol,
                selected_candidate_id=requested_candidate,
                status="UNAVAILABLE",
                assessment=reason,
                outstanding_requirements=[
                    f"Run a backtest or experiment for {ticker_symbol} to generate statistical validation."
                ],
            )
            return StrategyResearchReport(
                ticker_symbol=ticker_symbol,
                commit_hash=running_commit,
                statistical_validation=empty_validation,
                assessment=empty_validation.assessment,
                outstanding_requirements=list(empty_validation.outstanding_requirements),
            )

        extracted = StrategySeriesExtractor.extract(primary_result)
        trade_periods_per_year = ReturnFrequencyEstimator.estimate_from_trades(
            primary_result.trades
        )
        series_periods_per_year = (
            ReturnFrequencyEstimator.estimate_from_timestamps(extracted.timestamps)
            if extracted.source == "snapshots"
            else trade_periods_per_year
        )
        validation = self._validation.validate(
            ticker_symbol=ticker_symbol,
            returns=extracted.strategy_returns,
            raw_trials=evidence.raw_trials,
            trial_return_matrix=evidence.trial_matrix,
            source_run_id=primary_result.session_id,
            periods_per_year=series_periods_per_year,
            market_returns=extracted.market_returns,
            positions=extracted.positions,
            selected_candidate_id=evidence.selected_candidate_id,
            campaign_id=evidence.campaign_id,
            total_campaign_trials=evidence.total_campaign_trials,
            failed_or_cancelled_trials=evidence.failed_or_cancelled_trials,
        )
        initial_balance = float(primary_result.initial_balance)
        robustness = self._robustness.analyze(
            primary_result.trades,
            initial_balance=initial_balance,
            periods_per_year=trade_periods_per_year,
        )
        liquidity = MarketLiquidityEstimator.estimate(
            primary_result.market_series,
            default_volume=CapitalSensitivityService.DEFAULT_BAR_NOTIONAL_VOLUME,
        )
        capacity = self._capacity.evaluate(
            ticker_symbol=ticker_symbol,
            trades=primary_result.trades,
            base_initial_balance=initial_balance,
            avg_bar_notional_volume=liquidity.avg_bar_notional_volume,
            avg_volatility=liquidity.avg_volatility,
            capital_tiers=capital_tiers or CapitalSensitivityService.DEFAULT_CAPITAL_TIERS,
            periods_per_year=trade_periods_per_year,
            liquidity_source_note=liquidity.to_note(),
        )
        drift_report = self._detect_drift_report(ticker_symbol, running_commit)
        drift_classification: Optional[ClassifiedDriftReport] = None
        if live_trades or drift_report is not None or (
            running_commit and validated_commit and running_commit != validated_commit
        ):
            drift_classification = DriftClassifier.classify(
                drift_report=drift_report,
                live_trades=live_trades,
                simulated_trades=primary_result.trades,
                running_commit_hash=running_commit,
                validated_commit_hash=validated_commit,
            )

        outstanding = list(validation.outstanding_requirements)
        outstanding.extend(robustness.notes)
        if capacity.max_practical_capital is None and capacity.tiers:
            outstanding.append("Strategy did not meet the Sharpe floor at any modeled capital tier.")
        if not live_trades and drift_report is None:
            outstanding.append("Accumulate live trading observations to evaluate live-vs-backtest drift.")
        elif drift_classification and drift_classification.findings:
            for finding in drift_classification.findings:
                outstanding.append(f"{finding.category.value}: {finding.summary}")

        return StrategyResearchReport(
            ticker_symbol=ticker_symbol,
            commit_hash=running_commit,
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
        avg_bar_notional_volume: Optional[float] = None,
        avg_volatility: Optional[float] = None,
    ) -> CapitalCapacityReport:
        """Run a custom capital-sensitivity ladder against the latest completed backtest."""
        evidence = self._load_backtest_evidence(ticker_symbol, None)
        primary_result = evidence.primary_result
        if primary_result is None:
            return CapitalCapacityReport(
                ticker_symbol=ticker_symbol,
                notes=[f"No completed backtest found for {ticker_symbol}."],
            )
        liquidity = MarketLiquidityEstimator.estimate(
            primary_result.market_series,
            default_volume=CapitalSensitivityService.DEFAULT_BAR_NOTIONAL_VOLUME,
        )
        effective_volume = (
            float(avg_bar_notional_volume)
            if avg_bar_notional_volume is not None
            else liquidity.avg_bar_notional_volume
        )
        effective_volatility = (
            float(avg_volatility)
            if avg_volatility is not None
            else liquidity.avg_volatility
        )
        source_note = (
            "Caller supplied explicit bar volume and volatility overrides."
            if avg_bar_notional_volume is not None and avg_volatility is not None
            else liquidity.to_note()
        )
        trade_periods_per_year = ReturnFrequencyEstimator.estimate_from_trades(
            primary_result.trades
        )
        return self._capacity.evaluate(
            ticker_symbol=ticker_symbol,
            trades=primary_result.trades,
            base_initial_balance=float(primary_result.initial_balance),
            avg_bar_notional_volume=effective_volume,
            avg_volatility=effective_volatility,
            capital_tiers=capital_tiers or CapitalSensitivityService.DEFAULT_CAPITAL_TIERS,
            periods_per_year=trade_periods_per_year,
            liquidity_source_note=source_note,
        )

    def _resolve_running_commit(self) -> Optional[str]:
        if self._vcs_service is None:
            return None
        try:
            return self._vcs_service.resolve_commit_hash("HEAD")
        except VcsError:
            return None

    def _detect_drift_report(
        self,
        ticker_symbol: str,
        commit_hash: Optional[str],
    ) -> Optional[DriftReport]:
        if self._drift_detect_fn is None:
            return None
        try:
            return self._drift_detect_fn(ticker_symbol, commit_hash=commit_hash)
        except Exception as exc:  # pylint: disable=broad-except
            self.app_logger.debug("Live drift detection unavailable for %s: %s", ticker_symbol, exc)
            return None

    def _load_backtest_evidence(  # pylint: disable=too-many-locals
        self,
        ticker_symbol: str,
        experiment_id: Optional[str],
        commit_hash: Optional[str] = None,
        candidate_id: Optional[str] = None,
    ) -> LoadedBacktestEvidence:
        strict_commit = commit_hash.strip() if commit_hash else None
        with self._db_manager.get_unit_of_work() as uow:
            bt_repo = uow.get_repository(PostgresBacktestRepository)
            exp_repo = uow.get_repository(PostgresExperimentRepository)

            candidates: list[tuple[Optional[str], BacktestResult]] = []
            raw_trials = 1
            validated_commit: Optional[str] = None
            exp_report: dict[str, object] = {}
            campaign_id: Optional[str] = None
            all_experiments = exp_repo.list_experiments(limit=self.SESSION_SCAN_LIMIT)

            exp = None
            if experiment_id:
                exp = exp_repo.get_experiment(experiment_id)
            else:
                exps = [
                    e for e in all_experiments
                    if (
                        self._tickers_match(e.get("ticker_symbol"), ticker_symbol)
                        and e.get("status") == "COMPLETED"
                        and self._commit_matches(e.get("base_commit_hash"), strict_commit)
                    )
                ]
                exp = exps[0] if exps else None

            if (
                exp
                and exp.get("status") == "COMPLETED"
                and self._commit_matches(exp.get("base_commit_hash"), strict_commit)
            ):
                validated_commit = exp.get("base_commit_hash")
                raw_spec = exp.get("spec")
                if isinstance(raw_spec, dict) and isinstance(raw_spec.get("campaign_id"), str):
                    campaign_id = raw_spec["campaign_id"].strip() or None
                raw_report = exp.get("report")
                if isinstance(raw_report, dict):
                    exp_report = raw_report
                bindings = exp.get("run_bindings") or []
                raw_trials = max(1, len(bindings))
                for binding in bindings:
                    sid = binding.get("backtest_session_id")
                    if sid:
                        res = bt_repo.get_result(sid)
                        if res is not None and self._tickers_match(res.ticker_symbol, ticker_symbol):
                            raw_cid = binding.get("candidate_id")
                            cid = str(raw_cid) if raw_cid else None
                            candidates.append((cid, res))

            ledger_summary = CampaignTrialLedger.summarize_experiments(
                experiments=all_experiments,
                ticker_symbol=ticker_symbol,
                campaign_id=campaign_id,
            )
            effective_raw_trials = max(
                raw_trials,
                len(candidates),
                ledger_summary.total_attempted_trials,
            )

            if not candidates and not experiment_id and not candidate_id:
                sessions = bt_repo.list_sessions(limit=self.SESSION_SCAN_LIMIT)
                for session in sessions:
                    if (
                        session.status == ExecutionStatus.COMPLETED
                        and self._tickers_match(session.ticker_symbol, ticker_symbol)
                        and self._commit_matches(session.commit_hash, strict_commit)
                    ):
                        res = bt_repo.get_result(session.id)
                        if res is not None:
                            candidates.append((None, res))
                            validated_commit = session.commit_hash or validated_commit
                            break

        if not candidates:
            return LoadedBacktestEvidence(
                primary_result=None,
                selected_candidate_id=candidate_id,
                trial_matrix=None,
                raw_trials=effective_raw_trials,
                validated_commit=validated_commit,
                campaign_id=campaign_id,
                total_campaign_trials=ledger_summary.total_attempted_trials or None,
                failed_or_cancelled_trials=ledger_summary.failed_or_cancelled_trials,
            )

        selected_cid, primary = self._select_primary_candidate(
            candidates=candidates,
            exp_report=exp_report,
            requested_candidate_id=candidate_id,
        )
        if primary is None:
            return LoadedBacktestEvidence(
                primary_result=None,
                selected_candidate_id=selected_cid,
                trial_matrix=None,
                raw_trials=effective_raw_trials,
                validated_commit=validated_commit,
                campaign_id=campaign_id,
                total_campaign_trials=ledger_summary.total_attempted_trials or None,
                failed_or_cancelled_trials=ledger_summary.failed_or_cancelled_trials,
            )

        trial_matrix = self._build_trial_matrix([res for _, res in candidates])
        return LoadedBacktestEvidence(
            primary_result=primary,
            selected_candidate_id=selected_cid,
            trial_matrix=trial_matrix,
            raw_trials=effective_raw_trials,
            validated_commit=validated_commit,
            campaign_id=campaign_id,
            total_campaign_trials=ledger_summary.total_attempted_trials or None,
            failed_or_cancelled_trials=ledger_summary.failed_or_cancelled_trials,
        )

    @classmethod
    def _select_primary_candidate(
        cls,
        candidates: list[tuple[Optional[str], BacktestResult]],
        exp_report: dict[str, object],
        requested_candidate_id: Optional[str] = None,
    ) -> tuple[Optional[str], Optional[BacktestResult]]:
        if requested_candidate_id:
            for cid, res in candidates:
                if cid == requested_candidate_id:
                    return cid, res
            return requested_candidate_id, None

        with_trades = [item for item in candidates if item[1].trades]
        if not with_trades:
            current = next(
                (item for item in candidates if item[0] == "cand_current"),
                candidates[0],
            )
            return current

        report_candidates = exp_report.get("candidates")
        cand_map = report_candidates if isinstance(report_candidates, dict) else {}

        def _score(item: tuple[Optional[str], BacktestResult]) -> tuple[int, float, int, int]:
            cid, res = item
            wf_oos = cls._extract_candidate_wf_oos(cand_map, cid)
            init_bal = float(res.initial_balance)
            net_ret = (
                ((float(res.final_equity) - init_bal) / init_bal) * 100.0
                if init_bal > 1e-9
                else 0.0
            )
            not_random = 0 if (cid and "random_control" in cid) else 1
            if wf_oos is not None:
                return (1, wf_oos, len(res.trades), not_random)
            return (0, net_ret, len(res.trades), not_random)

        return max(with_trades, key=_score)

    @staticmethod
    def _extract_candidate_wf_oos(
        cand_map: dict[str, object],
        candidate_id: Optional[str],
    ) -> Optional[float]:
        if not candidate_id:
            return None
        entry = cand_map.get(candidate_id)
        if not isinstance(entry, dict):
            return None
        wf = entry.get("walk_forward")
        if not isinstance(wf, dict):
            return None
        raw = wf.get("aggregate_oos_return_pct")
        if raw is None:
            raw = wf.get("out_of_sample_return_pct")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return float(raw)
        return None

    @staticmethod
    def _commit_matches(candidate: Optional[str], target: Optional[str]) -> bool:
        if not target:
            return True
        if not candidate:
            return False
        cand = candidate.strip()
        tgt = target.strip()
        return (
            cand == tgt
            or (len(tgt) >= 7 and cand.startswith(tgt))
            or (len(cand) >= 7 and tgt.startswith(cand))
        )

    @staticmethod
    def _normalize_ticker(symbol: str) -> str:
        return symbol.strip().replace("/", "_").replace("-", "_").upper()

    @classmethod
    def _tickers_match(cls, candidate: Optional[str], target: str) -> bool:
        if not candidate:
            return False
        return cls._normalize_ticker(candidate) == cls._normalize_ticker(target)

    def _load_live_trades(self, ticker_symbol: str) -> list:
        try:
            with self._db_manager.get_unit_of_work() as uow:
                trade_repo = uow.get_repository(PostgresTradeRepository)
                return list(
                    trade_repo.get_recent_by_ticker_symbol(
                        ticker_symbol,
                        limit=self.LIVE_TRADE_LIMIT,
                    )
                )
        except Exception as exc:  # pylint: disable=broad-except
            self.app_logger.debug(
                "Could not load live trades for %s research report: %s",
                ticker_symbol,
                exc,
            )
            return []

    @staticmethod
    def _extract_return_series(result: BacktestResult) -> list[float]:
        snapshots = result.portfolio_snapshots
        if snapshots and len(snapshots) >= 6:
            equities = np.array([float(pt.equity) for pt in snapshots], dtype=np.float64)
            prev = equities[:-1]
            curr = equities[1:]
            valid = prev > 1e-9
            rets = np.where(valid, (curr - prev) / np.where(valid, prev, 1.0), 0.0)
            return [float(x) for x in rets]
        return [float(t.return_pct) / 100.0 for t in result.trades]

    @classmethod
    def _build_trial_matrix(cls, results: list[BacktestResult]) -> Optional[list[list[float]]]:
        """Build a timestamp-aligned T x N matrix across candidate return series."""
        if len(results) < 2:
            return None
        extracted = [StrategySeriesExtractor.extract(res) for res in results]
        if all(series.source == "snapshots" for series in extracted):
            return cls._align_snapshot_series(extracted)
        return cls._align_bucketed_series(extracted)

    @staticmethod
    def _align_snapshot_series(extracted: list) -> Optional[list[list[float]]]:
        maps: list[dict[float, float]] = []
        common_ts: Optional[set[float]] = None
        for series in extracted:
            ts_map = dict(zip(series.timestamps, series.strategy_returns))
            maps.append(ts_map)
            keys = set(ts_map.keys())
            common_ts = keys if common_ts is None else (common_ts & keys)
        if not common_ts or len(common_ts) < 8:
            return None
        ordered_ts = sorted(common_ts)
        matrix = np.column_stack(
            [
                np.asarray([ts_map[ts] for ts in ordered_ts], dtype=np.float64)
                for ts_map in maps
            ]
        )
        return matrix.tolist()

    @staticmethod
    def _align_bucketed_series(extracted: list) -> Optional[list[list[float]]]:
        non_empty = [series for series in extracted if series.timestamps]
        if len(non_empty) < 2:
            return None
        starts = [min(series.timestamps) for series in non_empty]
        ends = [max(series.timestamps) for series in non_empty]
        overlap_start = max(starts)
        overlap_end = min(ends)
        if overlap_end <= overlap_start:
            return None
        span_seconds = overlap_end - overlap_start
        bucket_seconds = 3600.0 if span_seconds < 10.0 * 86_400.0 else 86_400.0
        first_bucket = int(overlap_start // bucket_seconds)
        last_bucket = int(overlap_end // bucket_seconds)
        num_buckets = (last_bucket - first_bucket) + 1
        if num_buckets < 8:
            return None

        columns: list[np.ndarray] = []
        for series in extracted:
            compounded = np.ones(num_buckets, dtype=np.float64)
            for ts, ret in zip(series.timestamps, series.strategy_returns):
                bucket = int(ts // bucket_seconds) - first_bucket
                if 0 <= bucket < num_buckets:
                    compounded[bucket] *= max(1e-6, 1.0 + float(ret))
            columns.append(compounded - 1.0)
        return np.column_stack(columns).tolist()

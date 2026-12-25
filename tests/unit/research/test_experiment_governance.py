from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock

import numpy as np
import pytest

from api.interfaces.backtest_request import ExecutionConfiguration
from api.interfaces.experiment import (
    CandidateType,
    CreateExperimentRequest,
    ExperimentCandidate,
    ExperimentStatus,
)
from src.backtest.domain.result import BacktestResult, PortfolioSnapshot
from src.research.governance import (
    CampaignTrialLedger,
    ExperimentBudget,
    ExperimentBudgetEnforcer,
    ExperimentBudgetExceededError,
)
from src.research.validation.statistical_validation_service import (
    StatisticalValidationService,
)
from src.server.services.research_report_service import ResearchReportService


class _GovernanceFixtures:
    @staticmethod
    def candidate(
            candidate_id: str,
            weights: dict[str, float] | None = None,
            consensus: dict[str, float] | None = None,
    ) -> ExperimentCandidate:
        return ExperimentCandidate(
            candidate_id=candidate_id,
            name=f"Candidate {candidate_id}",
            candidate_type=CandidateType.PROPOSED_WEIGHTS,
            strategy_weights=weights or {},
            consensus_override=consensus,
        )

    @staticmethod
    def experiment_dict(
            experiment_id: str,
            status: str,
            ticker_symbol: str = "BTC_USD",
            campaign_id: str | None = "camp-1",
            trial_count: int = 2,
            with_bindings: bool = True,
    ) -> dict[str, object]:
        candidates = [
            {"candidate_id": f"c{idx}"} for idx in range(trial_count)
        ]
        bindings = (
            [
                {
                    "candidate_id": f"c{idx}",
                    "backtest_session_id": f"{experiment_id}_s{idx}",
                }
                for idx in range(trial_count)
            ]
            if with_bindings
            else []
        )
        return {
            "experiment_id": experiment_id,
            "ticker_symbol": ticker_symbol,
            "status": status,
            "base_commit_hash": "a" * 40,
            "spec": {
                "campaign_id": campaign_id,
                "candidates": candidates,
            },
            "run_bindings": bindings,
        }

    @staticmethod
    def backtest_result(session_id: str) -> BacktestResult:
        rng = np.random.default_rng(7)
        equity = 10_000.0
        snapshots: list[PortfolioSnapshot] = []
        base_ts = 1_700_000_000
        for idx in range(80):
            equity *= 1.0 + float(rng.normal(0.002, 0.01))
            snapshots.append(
                PortfolioSnapshot(
                    timestamp=base_ts + idx * 86_400,
                    cash=Decimal(f"{equity:.2f}"),
                    positions={},
                    equity=Decimal(f"{equity:.2f}"),
                )
            )
        return BacktestResult(
            session_id=session_id,
            ticker_symbol="BTC_USD",
            initial_balance=Decimal("10000"),
            final_balance=Decimal(f"{equity:.2f}"),
            final_equity=Decimal(f"{equity:.2f}"),
            execution=ExecutionConfiguration(),
            trades=[],
            portfolio_snapshots=snapshots,
        )

    @staticmethod
    def make_uow_db(repo_map: dict[type, object]) -> MagicMock:
        uow = MagicMock()
        uow.__enter__.return_value = uow
        uow.__exit__.return_value = False
        uow.get_repository.side_effect = lambda cls: repo_map[cls]
        db_manager = MagicMock()
        db_manager.get_unit_of_work.return_value = uow
        return db_manager


class TestExperimentBudgetEnforcer:
    def test_counts_distinct_tunable_parameters_across_candidates(self) -> None:
        candidates = [
            _GovernanceFixtures.candidate(
                "c1", weights={"s1": 1.0, "s2": 0.5}, consensus={"buy": 0.6}
            ),
            _GovernanceFixtures.candidate(
                "c2", weights={"s1": 1.5, "s2": 0.8}, consensus={"buy": 0.7}
            ),
        ]

        assert ExperimentBudgetEnforcer.count_tunable_parameters(candidates) == 3

    def test_enforce_raises_when_trial_budget_exceeded(self) -> None:
        budget = ExperimentBudget(max_trials=5, max_tunable_parameters=4)
        candidates = [_GovernanceFixtures.candidate("c1", weights={"s1": 1.0})]

        with pytest.raises(ExperimentBudgetExceededError, match="Trial budget exceeded"):
            ExperimentBudgetEnforcer.enforce(
                budget=budget,
                prior_trials=5,
                candidates=candidates,
                campaign_id="camp-1",
            )

    def test_enforce_raises_when_parameter_budget_exceeded(self) -> None:
        budget = ExperimentBudget(max_trials=20, max_tunable_parameters=2)
        candidates = [
            _GovernanceFixtures.candidate(
                "c1", weights={"s1": 1.0, "s2": 1.0, "s3": 1.0}
            )
        ]

        with pytest.raises(
            ExperimentBudgetExceededError, match="Parameter budget exceeded"
        ):
            ExperimentBudgetEnforcer.enforce(
                budget=budget,
                prior_trials=0,
                candidates=candidates,
            )

    def test_soft_limit_reports_violations_without_raising(self) -> None:
        budget = ExperimentBudget(
            max_trials=2, max_tunable_parameters=1, enforce_hard_limit=False
        )
        candidates = [
            _GovernanceFixtures.candidate("c1", weights={"s1": 1.0, "s2": 2.0})
        ]

        result = ExperimentBudgetEnforcer.enforce(
            budget=budget,
            prior_trials=2,
            candidates=candidates,
            campaign_id="camp-soft",
        )

        assert result.allowed is False
        assert len(result.violations) == 2


class TestCampaignTrialLedger:
    def test_counts_completed_failed_and_cancelled_trials_and_excludes_self(
            self,
    ) -> None:
        experiments = [
            _GovernanceFixtures.experiment_dict("exp_1", "COMPLETED", trial_count=2),
            _GovernanceFixtures.experiment_dict(
                "exp_2", "FAILED", trial_count=3, with_bindings=False
            ),
            _GovernanceFixtures.experiment_dict("exp_3", "CANCELLED", trial_count=1),
            _GovernanceFixtures.experiment_dict("exp_4", "DRAFT", trial_count=4),
            _GovernanceFixtures.experiment_dict(
                "exp_5", "COMPLETED", campaign_id="other-camp", trial_count=10
            ),
            _GovernanceFixtures.experiment_dict(
                "exp_6", "COMPLETED", ticker_symbol="ETH_USD", trial_count=5
            ),
        ]

        summary = CampaignTrialLedger.summarize_experiments(
            experiments=experiments,
            ticker_symbol="btc/usd",
            campaign_id="camp-1",
            exclude_experiment_id="exp_3",
        )

        assert summary.total_experiments == 2
        assert summary.completed_experiments == 1
        assert summary.failed_or_cancelled_experiments == 1
        assert summary.total_attempted_trials == 5
        assert summary.failed_or_cancelled_trials == 3
        assert summary.completed_session_ids == ["exp_1_s0", "exp_1_s1"]


class TestGovernanceServiceIntegration:
    def test_create_experiment_enforces_campaign_budget(self) -> None:
        from src.agent import AgentGateway  # noqa: F401
        from src.database.repositories.providers.postgres_experiment_repository import (
            PostgresExperimentRepository,
        )
        from src.server.services.experiment_application_service import (
            ExperimentApplicationService,
        )

        exp_repo = MagicMock()
        exp_repo.list_experiments.return_value = [
            _GovernanceFixtures.experiment_dict("exp_prev", "FAILED", trial_count=4)
        ]
        db_manager = _GovernanceFixtures.make_uow_db(
            {PostgresExperimentRepository: exp_repo}
        )
        vcs = MagicMock()
        vcs.resolve_commit_hash.return_value = "a" * 40
        backtest_service = MagicMock()
        backtest_service.create_branch.return_value = {"branch_id": "br_1"}
        service = ExperimentApplicationService(
            db_manager=db_manager,
            vcs_service=vcs,
            backtest_service=backtest_service,
        )
        service._load_asset_strategy_weights = MagicMock(return_value={"s1": 1.0})

        req = CreateExperimentRequest(
            name="Budgeted Run",
            ticker_symbol="BTC_USD",
            campaign_id="camp-1",
            budget=ExperimentBudget(max_trials=5, max_tunable_parameters=5),
        )

        with pytest.raises(ExperimentBudgetExceededError, match="Trial budget exceeded"):
            service.create_experiment(req)

        exp_repo.save_experiment.assert_not_called()

    def test_start_experiment_excludes_current_experiment_from_prior_count(
            self,
    ) -> None:
        from src.agent import AgentGateway  # noqa: F401
        from src.database.repositories.providers.postgres_experiment_repository import (
            PostgresExperimentRepository,
        )
        from src.server.services.experiment_application_service import (
            ExperimentApplicationService,
        )

        current_exp = {
            "experiment_id": "exp_cur",
            "ticker_symbol": "BTC_USD",
            "status": ExperimentStatus.FAILED.value,
            "base_commit_hash": "a" * 40,
            "spec": {
                "name": "Retryable",
                "ticker_symbol": "BTC_USD",
                "base_commit_hash": "a" * 40,
                "branch_id": "br_1",
                "campaign_id": "camp-1",
                "budget": {
                    "max_trials": 3,
                    "max_tunable_parameters": 5,
                    "enforce_hard_limit": True,
                },
                "candidates": [
                    {
                        "candidate_id": "cand_current",
                        "name": "Current",
                        "candidate_type": CandidateType.CURRENT_CONFIG.value,
                        "strategy_weights": {"s1": 1.0},
                    }
                ],
            },
            "run_bindings": [
                {"candidate_id": "cand_current", "backtest_session_id": "old_s"}
            ],
        }
        exp_repo = MagicMock()
        exp_repo.get_experiment.return_value = current_exp
        exp_repo.list_experiments.return_value = [
            current_exp,
            _GovernanceFixtures.experiment_dict("exp_other", "COMPLETED", trial_count=2),
        ]
        db_manager = _GovernanceFixtures.make_uow_db(
            {PostgresExperimentRepository: exp_repo}
        )
        service = ExperimentApplicationService(
            db_manager=db_manager,
            vcs_service=MagicMock(),
            backtest_service=MagicMock(),
        )
        service._dispatch_candidate_runs = MagicMock(return_value=[])
        service._spawn_monitor = MagicMock()

        result = service.start_experiment("exp_cur")

        assert result is not None
        exp_repo.save_experiment.assert_called()

    def test_validation_service_records_failed_or_cancelled_trials_in_dsr(
            self,
    ) -> None:
        rng = np.random.default_rng(123)
        returns = rng.normal(0.004, 0.01, size=80).tolist()
        service = StatisticalValidationService(placebo_count=10, bootstrap_samples=50)

        baseline = service.validate(
            ticker_symbol="BTC_USD",
            returns=returns,
            raw_trials=2,
            campaign_id="camp-1",
            total_campaign_trials=2,
            failed_or_cancelled_trials=0,
        )
        deflated = service.validate(
            ticker_symbol="BTC_USD",
            returns=returns,
            raw_trials=20,
            campaign_id="camp-1",
            total_campaign_trials=20,
            failed_or_cancelled_trials=18,
        )

        assert deflated.campaign_id == "camp-1"
        assert deflated.total_campaign_trials == 20
        assert deflated.failed_or_cancelled_trials == 18
        assert deflated.deflated_sharpe is not None
        assert baseline.deflated_sharpe is not None
        assert (
            deflated.deflated_sharpe.deflated_sharpe_ratio
            <= baseline.deflated_sharpe.deflated_sharpe_ratio
        )
        assert any(
            "failed or cancelled trial(s)" in item
            for item in deflated.outstanding_requirements
        )

    def test_research_report_service_includes_failed_campaign_trials(self) -> None:
        from src.database.repositories.providers.postgres_backtest_repository import (
            PostgresBacktestRepository,
        )
        from src.database.repositories.providers.postgres_experiment_repository import (
            PostgresExperimentRepository,
        )
        from src.database.repositories.providers.postgres_trade_repository import (
            PostgresTradeRepository,
        )

        completed_exp = _GovernanceFixtures.experiment_dict(
            "exp_ok", "COMPLETED", campaign_id="camp-1", trial_count=1
        )
        failed_exp = _GovernanceFixtures.experiment_dict(
            "exp_fail",
            "FAILED",
            campaign_id="camp-1",
            trial_count=9,
            with_bindings=False,
        )
        exp_repo = MagicMock()
        exp_repo.list_experiments.return_value = [completed_exp, failed_exp]
        bt_repo = MagicMock()
        bt_repo.get_result.return_value = _GovernanceFixtures.backtest_result(
            "exp_ok_s0"
        )
        trade_repo = MagicMock()
        trade_repo.get_recent_by_ticker_symbol.return_value = []

        db_manager = _GovernanceFixtures.make_uow_db(
            {
                PostgresExperimentRepository: exp_repo,
                PostgresBacktestRepository: bt_repo,
                PostgresTradeRepository: trade_repo,
            }
        )
        report_service = ResearchReportService(
            db_manager=db_manager,
            validation_service=StatisticalValidationService(
                placebo_count=10, bootstrap_samples=50
            ),
        )

        report = report_service.build_report("BTC_USD")

        assert report.statistical_validation.campaign_id == "camp-1"
        assert report.statistical_validation.total_campaign_trials == 10
        assert report.statistical_validation.failed_or_cancelled_trials == 9
        assert report.statistical_validation.deflated_sharpe is not None
        assert report.statistical_validation.deflated_sharpe.raw_trials == 10

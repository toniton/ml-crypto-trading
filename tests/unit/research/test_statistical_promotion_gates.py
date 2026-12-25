from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from api.interfaces.promotion import (
    GateCheckStatus,
    GateDecision,
    PromotionPolicyConfig,
    UpdatePromotionPolicyRequest,
)
from api.interfaces.research import (
    ConfidenceIntervalDTO,
    DeflatedSharpeResult,
    PboResult,
    PlaceboTestResult,
    ReturnInferenceResult,
    RobustnessReport,
    StatisticalValidationReport,
    StrategyResearchReport,
)
from src.database.dao.promotion_policy_dao import PromotionPolicyDao
from src.database.repositories.providers.postgres_promotion_repository import (
    PostgresPromotionPolicyRepository,
)
from src.server.services.main_promotion_service import MainPromotionService
from src.server.services.promotion_policy import PromotionPolicy


class _PromotionGateFixtures:
    @staticmethod
    def build_research_report(
            *,
            status: str = "SUFFICIENT",
            effective_n: float = 60.0,
            dsr: float = 0.98,
            pbo: float | None = 0.25,
            placebo_p: float | None = 0.02,
            break_even_mult: float | None = 2.1,
    ) -> StrategyResearchReport:
        ci = ConfidenceIntervalDTO(lower=0.1, upper=1.5)
        inference = (
            ReturnInferenceResult(
                sharpe_ratio=1.8,
                adjusted_sharpe_se=0.3,
                t_statistic=3.2,
                p_value=0.001,
                skewness=0.1,
                excess_kurtosis=0.5,
                lag1_autocorrelation=0.05,
                effective_sample_size=effective_n,
                raw_sample_size=80,
                periods_per_year=252.0,
                sharpe_ci=ci,
                mean_return_ci=ConfidenceIntervalDTO(lower=0.001, upper=0.005),
                max_drawdown_pct=5.0,
                max_drawdown_ci=ConfidenceIntervalDTO(lower=2.0, upper=8.0),
            )
            if status == "SUFFICIENT"
            else None
        )
        deflated = (
            DeflatedSharpeResult(
                observed_sharpe=1.8,
                expected_max_sharpe=0.7,
                deflated_sharpe_ratio=dsr,
                raw_trials=5,
                effective_trials=3.2,
                haircut_pct=10.0,
                significant=dsr >= 0.95,
            )
            if status == "SUFFICIENT"
            else None
        )
        pbo_result = (
            PboResult(pbo=pbo, available=True, num_blocks=8, num_splits=10)
            if pbo is not None
            else PboResult(available=False)
        )
        placebo_result = (
            PlaceboTestResult(
                placebo_count=40,
                observed_sharpe=1.8,
                empirical_p_value=placebo_p,
                outperformed_count=39,
                available=True,
            )
            if placebo_p is not None
            else PlaceboTestResult(available=False)
        )
        return StrategyResearchReport(
            ticker_symbol="BTC_USD",
            commit_hash="a" * 40,
            statistical_validation=StatisticalValidationReport(
                ticker_symbol="BTC_USD",
                status=status,  # type: ignore[arg-type]
                inference=inference,
                deflated_sharpe=deflated,
                pbo=pbo_result,
                placebo=placebo_result,
            ),
            robustness=RobustnessReport(break_even_cost_multiplier=break_even_mult),
        )

    @staticmethod
    def passing_candidate_and_experiment() -> tuple[dict[str, object], dict[str, object]]:
        candidate = {
            "candidate_id": "cand_1",
            "strategy_weights": {"s1": 1.0},
            "candidate_commit_hash": "a" * 40,
        }
        experiment = {
            "experiment_id": "exp_1",
            "base_commit_hash": "a" * 40,
            "run_bindings": [{"candidate_id": "cand_1", "backtest_session_id": "bt_1"}],
        }
        return candidate, experiment

    @staticmethod
    def passing_sim_inputs() -> tuple[dict[str, object], dict[str, object], dict[str, object]]:
        metrics = {"executed_trades": 20, "max_drawdown_pct": 5.0, "net_return_pct": 8.0}
        baseline = {"net_return_pct": 4.0}
        diagnostics = {"telemetry_available": True, "runtime_errors_count": 0}
        return metrics, baseline, diagnostics


class TestStatisticalPromotionGates:
    def test_default_policy_disables_statistical_checks_for_backwards_compat(self) -> None:
        policy = PromotionPolicy()
        candidate, experiment = _PromotionGateFixtures.passing_candidate_and_experiment()
        metrics, baseline, diagnostics = _PromotionGateFixtures.passing_sim_inputs()

        assert policy.require_statistical_validation is False
        assert policy.evaluate_gate_a(candidate, experiment).decision == GateDecision.PASS
        assert (
            policy.evaluate_gate_b(metrics, baseline, diagnostics).decision
            == GateDecision.PASS
        )

    def test_gate_a_and_b_pass_when_all_statistical_thresholds_met(self) -> None:
        policy = PromotionPolicy(require_statistical_validation=True)
        report = _PromotionGateFixtures.build_research_report()
        candidate, experiment = _PromotionGateFixtures.passing_candidate_and_experiment()
        metrics, baseline, diagnostics = _PromotionGateFixtures.passing_sim_inputs()

        gate_a = policy.evaluate_gate_a(candidate, experiment, research_report=report)
        gate_b = policy.evaluate_gate_b(
            metrics, baseline, diagnostics, research_report=report
        )

        assert gate_a.decision == GateDecision.PASS
        assert gate_b.decision == GateDecision.PASS

    def test_missing_or_insufficient_report_fails_gate_a_and_inconclusive_gate_b(
            self,
    ) -> None:
        policy = PromotionPolicy(require_statistical_validation=True)
        candidate, experiment = _PromotionGateFixtures.passing_candidate_and_experiment()
        metrics, baseline, diagnostics = _PromotionGateFixtures.passing_sim_inputs()

        gate_a_missing = policy.evaluate_gate_a(candidate, experiment, research_report=None)
        gate_b_missing = policy.evaluate_gate_b(
            metrics, baseline, diagnostics, research_report=None
        )
        insufficient = _PromotionGateFixtures.build_research_report(
            status="INSUFFICIENT_DATA"
        )
        gate_b_insuff = policy.evaluate_gate_b(
            metrics, baseline, diagnostics, research_report=insufficient
        )

        assert gate_a_missing.decision == GateDecision.FAIL
        assert gate_b_missing.decision == GateDecision.INCONCLUSIVE
        assert gate_b_insuff.decision == GateDecision.INCONCLUSIVE

    def test_each_statistical_threshold_failure_blocks_gate_b(self) -> None:
        policy = PromotionPolicy(require_statistical_validation=True)
        metrics, baseline, diagnostics = _PromotionGateFixtures.passing_sim_inputs()
        cases = [
            ({"effective_n": 10.0}, "statistical_effective_sample_size"),
            ({"dsr": 0.70}, "statistical_deflated_sharpe_ratio"),
            ({"pbo": 0.65}, "statistical_pbo"),
            ({"placebo_p": 0.25}, "statistical_placebo_p_value"),
            ({"break_even_mult": 1.1}, "robustness_break_even_cost_multiplier"),
        ]

        for overrides, expected_check_name in cases:
            report = _PromotionGateFixtures.build_research_report(**overrides)
            result = policy.evaluate_gate_b(
                metrics, baseline, diagnostics, research_report=report
            )
            assert result.decision == GateDecision.FAIL
            failed = {c.name for c in result.checks if c.status == GateCheckStatus.FAILED}
            assert expected_check_name in failed

    def test_main_promotion_service_re_evaluates_persisted_research_report(self) -> None:
        policy = PromotionPolicy(require_statistical_validation=True)
        good_report = _PromotionGateFixtures.build_research_report(dsr=0.99)
        bad_report = _PromotionGateFixtures.build_research_report(dsr=0.40)

        def _sim_record(research_payload: dict[str, object]) -> dict[str, object]:
            return {
                "summary_metrics": {
                    "executed_trades": 15,
                    "max_drawdown_pct": 4.0,
                    "net_return_pct": 7.0,
                },
                "report_payload": {
                    "baseline_comparison": {
                        "baseline_available": True,
                        "baseline_net_return_pct": 2.0,
                    },
                    "operational_diagnostics": {
                        "telemetry_available": True,
                        "runtime_errors_count": 0,
                    },
                    "research_report": research_payload,
                },
            }

        assert (
            MainPromotionService._evaluate_report_against_policy(  # pylint: disable=protected-access
                _sim_record(good_report.model_dump(mode="json")), policy
            ).decision
            == GateDecision.PASS
        )
        assert (
            MainPromotionService._evaluate_report_against_policy(  # pylint: disable=protected-access
                _sim_record(bad_report.model_dump(mode="json")), policy
            ).decision
            == GateDecision.FAIL
        )

    def test_promotion_policy_repository_round_trips_statistical_fields(self) -> None:
        engine = create_engine("sqlite:///:memory:")
        PromotionPolicyDao.__table__.create(bind=engine)
        session = sessionmaker(bind=engine)()
        repo = PostgresPromotionPolicyRepository(database_session=session)

        config = PromotionPolicyConfig(
            policy_id="default",
            require_statistical_validation=True,
            min_effective_sample_size=45.0,
            min_deflated_sharpe_ratio=0.97,
            max_pbo=0.35,
            max_placebo_p_value=0.02,
            min_break_even_cost_multiplier=2.0,
            updated_by="reviewer",
        )
        repo.save_policy(config.model_dump(mode="python"))
        session.commit()

        loaded = repo.get_policy("default")
        assert loaded is not None
        validated = PromotionPolicyConfig.model_validate(loaded)
        assert validated.require_statistical_validation is True
        assert validated.min_effective_sample_size == 45.0
        assert validated.min_deflated_sharpe_ratio == 0.97
        assert validated.max_pbo == 0.35
        assert validated.max_placebo_p_value == 0.02
        assert validated.min_break_even_cost_multiplier == 2.0

        update_req = UpdatePromotionPolicyRequest(
            require_statistical_validation=False,
            max_pbo=0.45,
        )
        assert update_req.require_statistical_validation is False
        assert update_req.max_pbo == 0.45
        session.close()
